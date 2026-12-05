# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }
"""HeirloomVault - a dead-man's-switch inheritance vault for GenLayer.

STEWARD REVIEW (v2) - what changed and why:

1. Transfers are never re-emitted and never move without the recipient. v1 had
   a `retry_payout` path that resent a transfer whenever the recipient had not
   confirmed it, so a recipient could receive twice by withholding
   confirmation. v2 emits nothing at claim time: `_open_payout` only reserves
   the slice (`allocated`, `pending`), and `confirm_payout` emits the transfer
   and marks it delivered in the same atomic write. A failed emission reverts
   that call, so the payout stays pending and retryable; a delivered payout is
   never emitted again. `disown_payout` (called before confirmation) returns the
   reserved slice to that same vault only, so one vault can never spend
   another vault's funds. `retry_payout` still exists but always reverts with
   the policy text, so old callers fail closed instead of re-paying.

2. Challenge bounties are deducted exactly once. v1 both reduced `deposit` and
   increased `distributed` by the bounty, charging the vault twice. v2 only
   allocates the bounty from the vault (allocated += bounty), leaves `deposit`
   untouched (the challenger's returned stake is not vault money), and counts
   only the bounty as vault-sourced value on confirmation. A rejected challenge
   adds its stake to the vault exactly once.

3. Rounding dust goes to the final beneficiary. The last unclaimed beneficiary
   receives free balance (deposit - allocated), so a 101-unit vault split 50/50
   settles as 50 + 51 instead of stranding 1 unit. A renounced (disowned) share
   is not reopened; its funds flow into that same final distribution, so the
   vault can still fully settle without ever paying the same obligation twice.

4. Payout and veto/challenge windows are mutually exclusive at the deadline.
   While `now <= claim_window_open(vault)` the owner may veto and outsiders may
   challenge; shares are only claimable when `now > claim_window_open(vault)`.
   There is no timestamp at which both branches are legal.

5. The AI never decides money on its own. Every positive verdict must quote
   text that the contract itself finds in the freshly fetched, normalized page,
   otherwise the call is indeterminate and reverts. HTML stripping keeps inline
   markup from splitting a marker.

Honest limits: a child transfer that the platform accepts but later bounces
leaves the payout pending; only the recipient can disown it, and disowning
forfeits that share. GenLayer validators are simulated on studionet, so real
cross-node LLM disagreement is not exercised here. AI judgments are always
corroborated by the deterministic quote check above.
"""

from genlayer import *
from genlayer.py.types import Address, u256
from typing import Any, Optional


# --- Tunables -------------------------------------------------------------

TOTAL_BPS = 10000
MIN_SHARE_BPS = 100
MAX_BENEFICIARIES = 16
MAX_LABEL_CHARS = 80
MAX_URL_CHARS = 300
MAX_SOURCE_BODY_CHARS = 6000
MAX_FINDING_CHARS = 400
CHALLENGER_BOUNTY_BPS = 500
CONFIDENCE_TOLERANCE = 25

STATE_DRAFT = "draft"
STATE_ACTIVE = "active"
STATE_EXECUTABLE = "executable"
STATE_SETTLED = "settled"
STATE_CANCELLED = "cancelled"

PAYOUT_PENDING = "pending"
PAYOUT_DELIVERED = "delivered"
PAYOUT_FAILED = "failed"


# --- Storage types --------------------------------------------------------

@allow_storage
class Vault:
    vault_id: str
    owner: Address
    owner_label: str
    state: str
    heartbeat_seconds: u256
    grace_seconds: u256
    challenge_seconds: u256
    created_at: u256
    activated_at: u256
    last_heartbeat: u256
    death_verified_at: u256
    evidence_url: str
    last_verdict: str
    last_marker_found: bool
    last_confidence: u256
    last_excerpt: str
    deposit: u256          # total GEN locked in this vault
    allocated: u256        # sum of every payout slice committed from the vault
    pending: u256          # part of `allocated` not yet acknowledged
    paid_out: u256         # part of `allocated` confirmed by recipients
    beneficiary_count: u256
    share_total: u256
    death_attempts: u256
    payout_count: u256
    challenger: str
    challenger_set: bool
    challenge_url: str
    challenge_verdict: str
    challenge_at: u256

    def __init__(
        self,
        vault_id: str,
        owner: Address,
        owner_label: str,
        heartbeat_seconds: u256,
        grace_seconds: u256,
        challenge_seconds: u256,
        deposit: u256,
        now: u256,
    ):
        self.vault_id = vault_id
        self.owner = owner
        self.owner_label = owner_label
        self.state = STATE_DRAFT
        self.heartbeat_seconds = heartbeat_seconds
        self.grace_seconds = grace_seconds
        self.challenge_seconds = challenge_seconds
        self.created_at = now
        self.activated_at = u256(0)
        self.last_heartbeat = now
        self.death_verified_at = u256(0)
        self.evidence_url = ""
        self.last_verdict = ""
        self.last_marker_found = False
        self.last_confidence = u256(0)
        self.last_excerpt = ""
        self.deposit = deposit
        self.allocated = u256(0)
        self.pending = u256(0)
        self.paid_out = u256(0)
        self.beneficiary_count = u256(0)
        self.share_total = u256(0)
        self.death_attempts = u256(0)
        self.payout_count = u256(0)
        self.challenger = ""
        self.challenger_set = False
        self.challenge_url = ""
        self.challenge_verdict = ""
        self.challenge_at = u256(0)


@allow_storage
class Beneficiary:
    vault_id: str
    account: Address
    label: str
    share_bps: u256
    claimed: bool
    allocated: u256
    paid: u256
    renounced: bool

    def __init__(self, vault_id: str, account: Address, label: str, share_bps: u256):
        self.vault_id = vault_id
        self.account = account
        self.label = label
        self.share_bps = share_bps
        self.claimed = False
        self.allocated = u256(0)
        self.paid = u256(0)
        self.renounced = False


@allow_storage
class Payout:
    """A reserved, single-emission obligation.

    The record is created and the slice reserved in the same write; the
    transfer itself is emitted exactly once by `confirm_payout`, atomically with
    the delivered marker. It can only move forward, never back into `pending`:
    `disown_payout` marks it failed and returns the reserved slice to its own
    vault. No function re-emits an amount.
    """
    payout_id: str
    vault_id: str
    recipient: Address
    amount: u256        # gross amount emitted
    vault_part: u256    # slice funded by this vault's deposit
    reason: str
    status: str
    created_at: u256
    settled_at: u256

    def __init__(self, payout_id: str, vault_id: str, recipient: Address, amount: u256,
                 vault_part: u256, reason: str, now: u256):
        self.payout_id = payout_id
        self.vault_id = vault_id
        self.recipient = recipient
        self.amount = amount
        self.vault_part = vault_part
        self.reason = reason
        self.status = PAYOUT_PENDING
        self.created_at = now
        self.settled_at = u256(0)


# --- Deterministic helpers ------------------------------------------------

def _now() -> u256:
    """Deterministic per-transaction timestamp (GenVM pins the clock)."""
    import datetime as _dt
    return u256(int(_dt.datetime.now(_dt.timezone.utc).timestamp()))


def _coerce_address(value) -> Address:
    if isinstance(value, Address):
        return value
    if isinstance(value, str):
        return Address(value)
    if isinstance(value, int):
        return Address(value.to_bytes(20, "big"))
    return Address(bytes(value))


def _validate_url(url: str) -> str:
    url = str(url).strip()
    if len(url) > MAX_URL_CHARS:
        raise gl.vm.UserError("evidence_url too long")
    if not (url.startswith("https://") or url.startswith("http://")):
        raise gl.vm.UserError("evidence_url must be an http(s) URL")
    return url


def _normalize_marker(value: str) -> str:
    return " ".join(str(value).lower().split())


BLOCK_TAGS = (
    "address", "article", "aside", "blockquote", "body", "br", "caption",
    "dd", "details", "div", "dl", "dt", "fieldset", "figcaption", "figure",
    "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "head", "header",
    "hr", "html", "iframe", "legend", "li", "link", "main", "meta", "nav",
    "noscript", "ol", "p", "pre", "script", "section", "style", "summary",
    "table", "tbody", "td", "tfoot", "th", "thead", "title", "tr", "ul",
)


def _strip_html(raw: str) -> str:
    """HTML-to-visible-text that does not split words at inline markup.

    Inline tags (b, i, span, a, em, ...) are removed with NO space at the tag
    boundary, so "Jo<b>hn</b> Smith" becomes "john smith" and a marker cannot
    escape detection by being styled. Block-level tags and comments still
    separate text runs, exactly as a browser renders them.
    """
    out = []
    i = 0
    n = len(raw)
    pending_space = False

    def push_text(chunk):
        nonlocal pending_space
        for ch in chunk:
            if ch.isspace():
                pending_space = True
                continue
            if pending_space and out:
                out.append(" ")
            pending_space = False
            out.append(ch)

    while i < n:
        ch = raw[i]
        if ch != "<":
            j = raw.find("<", i)
            if j == -1:
                j = n
            push_text(raw[i:j])
            i = j
            continue
        close = raw.find(">", i + 1)
        if close == -1:
            push_text(raw[i:])
            break
        tag = raw[i + 1:close].strip()
        i = close + 1
        if tag.startswith("!--"):
            end = raw.find("-->", i)
            i = end + 3 if end != -1 else n
            pending_space = True
            continue
        name = tag.split()[0].lstrip("/").lower() if tag else ""
        name = name.rstrip("/")
        if name in BLOCK_TAGS:
            pending_space = True
        # inline tags intentionally add no space
    text = "".join(out)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    text = text.replace("&lt;", "<").replace("&gt;", ">")
    text = text.replace("&quot;", '"').replace("&#39;", "'")
    return " ".join(text.split())


def _normalize_page(raw: str) -> str:
    return _strip_html(raw).lower()


def _parse_json_object(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        fence = chr(96) * 3
        if s.startswith(fence):
            first = s.find(chr(10))
            s = s[first + 1:] if first != -1 else s[3:]
            if s.endswith(fence):
                s = s[:-3]
            s = s.strip()
        try:
            data = json.loads(s)
        except (ValueError, TypeError):
            return None
        return data if isinstance(data, dict) else None
    return None


def _as_bool(value):
    """Strict boolean extraction: JSON booleans only, no truthiness."""
    if isinstance(value, bool):
        return value
    return None


def _as_confidence(value) -> int:
    try:
        n = int(value)
    except (ValueError, TypeError):
        return 0
    if n < 0:
        return 0
    if n > 100:
        return 100
    return n


def _bkey(vault_id: str, account) -> str:
    return str(vault_id) + "|" + str(account)


def _ikey(vault_id: str, index: int) -> str:
    return str(vault_id) + "#" + str(int(index))


DEATH_TERMS = ("passed away", "has died", "died", "deceased", "obituary", "rest in peace")
LIFE_TERMS = ("is alive", "still alive", "attended", "spoke", "will speak", "currently active")


def _deterministic_death_verdict(text: str, owner_label: str) -> Optional[dict]:
    """A local, reproducible decision when the page looks unambiguous."""
    target = _normalize_marker(owner_label)
    if target == "" or target not in text:
        return None
    hit = None
    for term in DEATH_TERMS:
        if term in text:
            hit = term
            break
    if hit is None:
        return None
    pos = text.find(target)
    start = max(0, pos - 120)
    excerpt = text[start:pos + len(target) + 160]
    return {"confirmed": True, "confidence": 100, "excerpt": excerpt,
            "marker_found": True, "reasoning": "deterministic death marker: " + hit}


def _deterministic_life_verdict(text: str, owner_label: str) -> Optional[dict]:
    target = _normalize_marker(owner_label)
    if target == "" or target not in text:
        return None
    hit = None
    for term in LIFE_TERMS:
        if term in text:
            hit = term
            break
    if hit is None:
        return None
    pos = text.find(target)
    start = max(0, pos - 120)
    excerpt = text[start:pos + len(target) + 160]
    return {"confirmed": True, "confidence": 100, "excerpt": excerpt,
            "marker_found": True, "reasoning": "deterministic liveness marker: " + hit}

# --- Nondeterministic pipeline -------------------------------------------

MIN_ABSENCE_CONFIDENCE = 60


def _inspect_evidence(evidence_url: str, owner_label: str, mode: str) -> dict:
    """Fetch the evidence page and ask the model for one boolean verdict.

    mode = "death": the page must establish that the owner died.
    mode = "life" : the page must establish that the owner is alive.

    A deterministic literal check runs first. When the model is consulted, a
    positive verdict is accepted only if its quote occurs in the freshly fetched,
    normalized text (the contract checks this itself). An uncorroborated match or
    a low-confidence absence is indeterminate, so no money ever moves on it.
    """
    try:
        response = gl.nondet.web.get(evidence_url)
        body = response.body.decode("utf-8")
    except Exception as exc:
        return {"ok": False, "reason": "fetch_failed: " + str(exc)[:160]}

    if len(body.strip()) == 0:
        return {"ok": False, "reason": "empty_document"}

    text = _normalize_page(body)
    marker_found = _normalize_marker(owner_label) in text

    if mode == "death":
        fixed = _deterministic_death_verdict(text, owner_label)
        instruction = (
            "Decide whether this page clearly reports that the following person "
            "is deceased: " + owner_label + ".\n"
            "Report confirmed = true only when the page states the person has died "
            "(obituary, death notice, 'died', 'assassinated', past-tense life dates). "
            "Report false when the page is about someone else, is ambiguous, or only "
            "discusses death in general."
        )
    else:
        fixed = _deterministic_life_verdict(text, owner_label)
        instruction = (
            "Decide whether this page shows that the following person is alive: "
            + owner_label + ".\n"
            "Report confirmed = true only when the page presents the person as alive "
            "or currently active (present-tense biography, recent activity, no death "
            "reported). Report false when the page reports a death or says nothing "
            "about this person."
        )

    if fixed is not None:
        return {"ok": True, "values": fixed}

    prompt = (
        "You are an inheritance claim examiner for a self-custody vault.\n"
        + instruction + "\n\n"
        "Evidence URL: " + evidence_url + "\n"
        "Page text:\n" + text[:MAX_SOURCE_BODY_CHARS] + "\n\n"
        "Quote one short verbatim sentence from the page that supports your verdict. "
        "If you cannot quote supporting text, report confirmed = false.\n\n"
        "Respond with ONLY a JSON object:\n"
        '{"confirmed": true or false, "confidence": <0-100>, '
        '"excerpt": "<verbatim sentence>", "reasoning": "<one or two sentences>"}'
    )

    try:
        parsed = gl.nondet.exec_prompt(prompt, response_format="json")
    except Exception as exc:
        return {"ok": False, "reason": "llm_failed: " + str(exc)[:160]}

    payload = _parse_json_object(parsed)
    if payload is None:
        return {"ok": False, "reason": "invalid_llm_response"}

    confirmed = _as_bool(payload.get("confirmed"))
    if confirmed is None:
        return {"ok": False, "reason": "confirmed_not_boolean"}

    confidence = _as_confidence(payload.get("confidence", 0))
    excerpt = str(payload.get("excerpt", ""))[:300]
    reasoning = str(payload.get("reasoning", ""))[:MAX_FINDING_CHARS]

    if confirmed:
        quote = _normalize_marker(excerpt)
        if len(quote) < 8 or quote not in text:
            return {"ok": False, "reason": "uncorroborated_quote"}
    elif confidence < MIN_ABSENCE_CONFIDENCE:
        return {"ok": False, "reason": "low_confidence_absence"}

    return {
        "ok": True,
        "values": {
            "confirmed": confirmed,
            "confidence": confidence,
            "excerpt": excerpt,
            "marker_found": marker_found,
            "reasoning": reasoning,
        },
    }


def _verdict_ok(data) -> bool:
    payload = _parse_json_object(data)
    if payload is None:
        return False
    if payload.get("ok") is not True:
        return False
    values = payload.get("values")
    if not isinstance(values, dict):
        return False
    if not isinstance(values.get("confirmed"), bool):
        return False
    confidence = values.get("confidence")
    if confidence is None:
        return False
    try:
        conf = int(confidence)
    except (ValueError, TypeError):
        return False
    return 0 <= conf <= 100


def _consensus_validator(leaders_res, evidence_url: str, owner_label: str, mode: str) -> bool:
    if not isinstance(leaders_res, gl.vm.Return):
        return False
    leader_data = leaders_res.calldata
    if not isinstance(leader_data, dict):
        return False
    if not _verdict_ok(leader_data):
        return False

    mine = _inspect_evidence(evidence_url, owner_label, mode)
    if not mine.get("ok"):
        return False

    leader_values = leader_data.get("values", {})
    my_values = mine.get("values", {})

    if leader_values.get("confirmed") != my_values.get("confirmed"):
        return False
    try:
        if abs(int(leader_values.get("confidence", 0)) - int(my_values.get("confidence", 0))) > CONFIDENCE_TOLERANCE:
            return False
    except (ValueError, TypeError):
        return False
    return True


# --- Contract -------------------------------------------------------------

class HeirloomVault(gl.Contract):
    vaults: TreeMap[str, Vault]
    beneficiaries: TreeMap[str, Beneficiary]
    payouts: TreeMap[str, Payout]
    vault_keys: TreeMap[str, str]
    beneficiary_keys: TreeMap[str, str]
    payout_keys: TreeMap[str, str]
    vault_count: u256
    payout_count: u256
    total_received: u256
    min_deposit: u256
    min_heartbeat_seconds: u256
    min_challenge: u256

    def __init__(self, min_deposit: int, min_heartbeat_seconds: int, min_challenge: int):
        if int(min_deposit) <= 0:
            raise gl.vm.UserError("min_deposit must be positive")
        if int(min_heartbeat_seconds) <= 0:
            raise gl.vm.UserError("min_heartbeat_seconds must be positive")
        if int(min_challenge) <= 0:
            raise gl.vm.UserError("min_challenge must be positive")
        self.vault_count = u256(0)
        self.payout_count = u256(0)
        self.total_received = u256(0)
        self.min_deposit = u256(int(min_deposit))
        self.min_heartbeat_seconds = u256(int(min_heartbeat_seconds))
        self.min_challenge = u256(int(min_challenge))

    # -- internal ----------------------------------------------------------

    def _vault_or_raise(self, vault_id: str) -> Vault:
        vault = self.vaults.get(str(vault_id))
        if vault is None:
            raise gl.vm.UserError("unknown vault_id")
        return vault

    def _beneficiary_or_raise(self, vault_id: str, account) -> Beneficiary:
        entry = self.beneficiaries.get(_bkey(vault_id, account))
        if entry is None:
            raise gl.vm.UserError("caller is not a beneficiary of this vault")
        return entry

    def _payout_or_raise(self, payout_id: str) -> Payout:
        payout = self.payouts.get(str(payout_id))
        if payout is None:
            raise gl.vm.UserError("unknown payout_id")
        return payout

    def _claim_window_open(self, vault: Vault) -> int:
        return int(vault.death_verified_at) + int(vault.challenge_seconds)

    def _free(self, vault: Vault) -> int:
        return int(vault.deposit) - int(vault.allocated)

    def _unclaimed_count(self, vault: Vault) -> int:
        count = 0
        for i in range(int(vault.beneficiary_count)):
            key = self.beneficiary_keys.get(_ikey(vault.vault_id, i))
            if key is None:
                continue
            entry = self.beneficiaries.get(str(key))
            if entry is not None and not entry.claimed:
                count += 1
        return count

    def _open_payout(self, vault: Vault, recipient: Address, amount: int, vault_part: int, reason: str) -> str:
        """Reserve `vault_part` inside THIS vault and record a pending payout.

        Nothing is emitted here. The reservation only moves accounting, so a
        pending payout can never be spent twice or borrowed from another vault.
        `confirm_payout` emits the transfer and marks it delivered in one atomic
        call; a failed emission reverts that whole call, leaving this payout
        pending and retryable without ever paying twice.
        """
        amount = int(amount)
        vault_part = int(vault_part)
        if amount <= 0:
            raise gl.vm.UserError("payout amount must be positive")
        if vault_part < 0 or vault_part > amount:
            raise gl.vm.UserError("invalid vault slice for this payout")
        if vault_part > self._free(vault):
            raise gl.vm.UserError("payout exceeds the vault's free balance")

        now = _now()
        payout_id = str(int(self.payout_count))
        payout = Payout(
            payout_id, vault.vault_id, recipient,
            u256(amount), u256(vault_part), reason, now,
        )
        self.payouts[payout_id] = payout
        self.payout_keys[_ikey(vault.vault_id, int(vault.payout_count))] = payout_id
        self.payout_count = self.payout_count + u256(1)

        vault.allocated = u256(int(vault.allocated) + vault_part)
        vault.pending = u256(int(vault.pending) + vault_part)
        vault.payout_count = vault.payout_count + u256(1)
        self.vaults[str(vault.vault_id)] = vault

        return payout_id

    # -- setup -------------------------------------------------------------

    @gl.public.write.payable
    def create_vault(
        self,
        owner_label: str,
        heartbeat_seconds: int,
        grace_seconds: int,
        challenge_seconds: int,
    ) -> dict:
        """Create a vault funded with the attached GEN. Beneficiaries and
        activation follow while the vault is still a draft."""
        label = " ".join(str(owner_label).split())
        if len(label) < 1 or len(label) > MAX_LABEL_CHARS:
            raise gl.vm.UserError("owner_label length out of range")

        heartbeat = int(heartbeat_seconds)
        if heartbeat < int(self.min_heartbeat_seconds):
            raise gl.vm.UserError("heartbeat_seconds below the protocol minimum")
        grace = int(grace_seconds)
        if grace < 0:
            raise gl.vm.UserError("grace_seconds must not be negative")
        challenge = int(challenge_seconds)
        if challenge < 0:
            raise gl.vm.UserError("challenge_seconds must not be negative")

        value = int(gl.message.value)
        if value < int(self.min_deposit):
            raise gl.vm.UserError("deposit below the minimum vault size")

        owner = gl.message.sender_address
        now = _now()
        vault_id = str(int(self.vault_count))
        vault = Vault(
            vault_id, owner, label,
            u256(heartbeat), u256(grace), u256(challenge), u256(value), now,
        )
        self.vaults[vault_id] = vault
        self.vault_keys[str(int(self.vault_count))] = vault_id
        self.vault_count = self.vault_count + u256(1)
        self.total_received = self.total_received + u256(value)
        return {
            "vault_id": vault_id,
            "owner": str(owner),
            "deposit": value,
            "heartbeat_seconds": heartbeat,
            "grace_seconds": grace,
            "challenge_seconds": challenge,
            "state": vault.state,
        }

    @gl.public.write
    def add_beneficiary(self, vault_id: str, account: Address, label: str, share_bps: int) -> dict:
        """Owner registers one beneficiary with a basis-point share."""
        vault = self._vault_or_raise(str(vault_id))
        if str(gl.message.sender_address) != str(vault.owner):
            raise gl.vm.UserError("only the vault owner can add beneficiaries")
        if vault.state != STATE_DRAFT:
            raise gl.vm.UserError("beneficiaries can only be added to a draft vault")

        beneficiary = _coerce_address(account)
        if str(beneficiary) == str(vault.owner):
            raise gl.vm.UserError("the owner cannot be a beneficiary")
        if self.beneficiaries.get(_bkey(vault_id, beneficiary)) is not None:
            raise gl.vm.UserError("beneficiary already registered")

        text = " ".join(str(label).split())
        if len(text) < 1 or len(text) > MAX_LABEL_CHARS:
            raise gl.vm.UserError("beneficiary label length out of range")

        share = int(share_bps)
        if share < MIN_SHARE_BPS:
            raise gl.vm.UserError("share below the protocol minimum")
        if int(vault.share_total) + share > TOTAL_BPS:
            raise gl.vm.UserError("shares would exceed 10000 bps")
        if int(vault.beneficiary_count) >= MAX_BENEFICIARIES:
            raise gl.vm.UserError("beneficiary limit reached")

        entry = Beneficiary(str(vault_id), beneficiary, text, u256(share))
        self.beneficiaries[_bkey(vault_id, beneficiary)] = entry
        self.beneficiary_keys[_ikey(vault_id, int(vault.beneficiary_count))] = _bkey(vault_id, beneficiary)
        vault.beneficiary_count = vault.beneficiary_count + u256(1)
        vault.share_total = vault.share_total + u256(share)
        self.vaults[str(vault_id)] = vault
        return {
            "vault_id": str(vault_id),
            "beneficiary": str(beneficiary),
            "label": text,
            "share_bps": share,
            "share_total": int(vault.share_total),
            "count": int(vault.beneficiary_count),
        }

    @gl.public.write
    def activate_vault(self, vault_id: str) -> dict:
        """Owner activates the vault once every basis point is assigned."""
        vault = self._vault_or_raise(str(vault_id))
        if str(gl.message.sender_address) != str(vault.owner):
            raise gl.vm.UserError("only the vault owner can activate")
        if vault.state != STATE_DRAFT:
            raise gl.vm.UserError("vault is not a draft")
        if int(vault.beneficiary_count) < 1:
            raise gl.vm.UserError("add at least one beneficiary first")
        if int(vault.share_total) != TOTAL_BPS:
            raise gl.vm.UserError("shares must sum to exactly 10000 bps")

        now = _now()
        vault.state = STATE_ACTIVE
        vault.activated_at = now
        vault.last_heartbeat = now
        self.vaults[str(vault_id)] = vault
        return {"vault_id": str(vault_id), "state": vault.state, "last_heartbeat": int(now)}

    @gl.public.write
    def heartbeat(self, vault_id: str) -> dict:
        """Owner proves liveness and pushes the inheritance clock forward."""
        vault = self._vault_or_raise(str(vault_id))
        if str(gl.message.sender_address) != str(vault.owner):
            raise gl.vm.UserError("only the vault owner can heartbeat")
        if vault.state != STATE_ACTIVE:
            raise gl.vm.UserError("vault is not active")
        now = _now()
        if int(now) < int(vault.last_heartbeat) + int(vault.heartbeat_seconds):
            raise gl.vm.UserError("heartbeat too early")
        vault.last_heartbeat = now
        self.vaults[str(vault_id)] = vault
        return {"vault_id": str(vault_id), "last_heartbeat": int(now), "state": vault.state}

    @gl.public.write.payable
    def deposit_more(self, vault_id: str) -> dict:
        """Owner adds GEN to an active vault."""
        vault = self._vault_or_raise(str(vault_id))
        if str(gl.message.sender_address) != str(vault.owner):
            raise gl.vm.UserError("only the vault owner can deposit")
        if vault.state != STATE_ACTIVE:
            raise gl.vm.UserError("vault is not active")
        value = int(gl.message.value)
        if value <= 0:
            raise gl.vm.UserError("send a positive deposit")
        vault.deposit = u256(int(vault.deposit) + value)
        self.vaults[str(vault_id)] = vault
        self.total_received = self.total_received + u256(value)
        return {"vault_id": str(vault_id), "deposit": int(vault.deposit), "free": self._free(vault)}
    # -- death claim -------------------------------------------------------

    @gl.public.write
    def open_claim(self, vault_id: str, evidence_url: str) -> dict:
        """Beneficiary opens a death claim backed by a public evidence URL."""
        vault = self._vault_or_raise(str(vault_id))
        self._beneficiary_or_raise(str(vault_id), gl.message.sender_address)

        if vault.state != STATE_ACTIVE:
            raise gl.vm.UserError("vault is not active")
        eligible_at = int(vault.last_heartbeat) + int(vault.heartbeat_seconds) + int(vault.grace_seconds)
        if int(_now()) < eligible_at:
            raise gl.vm.UserError("liveness window has not elapsed yet")

        url = _validate_url(evidence_url)
        owner_label = vault.owner_label

        def leader_fn():
            return _inspect_evidence(url, owner_label, "death")

        def validator_fn(leaders_res):
            return _consensus_validator(leaders_res, url, owner_label, "death")

        result = gl.vm.run_nondet_unsafe(leader_fn, validator_fn)
        if not _verdict_ok(result):
            reason = str(result.get("reason", "unknown")) if isinstance(result, dict) else "unknown"
            raise gl.vm.UserError("death verification indeterminate: " + reason[:120])

        values = result["values"]
        confirmed = values["confirmed"]
        confidence = _as_confidence(values.get("confidence", 0))
        excerpt = str(values.get("excerpt", ""))[:300]
        reasoning = str(values.get("reasoning", ""))[:MAX_FINDING_CHARS]

        vault.death_attempts = vault.death_attempts + u256(1)
        vault.last_marker_found = bool(values.get("marker_found"))
        vault.last_confidence = u256(confidence)
        vault.last_excerpt = excerpt
        if not confirmed:
            vault.last_verdict = "not_confirmed"
            vault.evidence_url = url
            self.vaults[str(vault_id)] = vault
            return {
                "vault_id": str(vault_id),
                "state": vault.state,
                "confirmed": False,
                "confidence": confidence,
                "reasoning": reasoning,
                "attempts": int(vault.death_attempts),
            }

        now = _now()
        vault.state = STATE_EXECUTABLE
        vault.death_verified_at = now
        vault.evidence_url = url
        vault.last_verdict = "death_confirmed"
        self.vaults[str(vault_id)] = vault
        return {
            "vault_id": str(vault_id),
            "state": vault.state,
            "confirmed": True,
            "confidence": confidence,
            "excerpt": excerpt,
            "claims_open_at": int(now) + int(vault.challenge_seconds),
        }

    @gl.public.write
    def veto_claim(self, vault_id: str) -> dict:
        """Owner cancels a false or premature death claim with a heartbeat.

        Allowed exactly for `now <= claim_window_open`; shares are claimable only
        for `now > claim_window_open`, so the two windows never overlap."""
        vault = self._vault_or_raise(str(vault_id))
        if str(gl.message.sender_address) != str(vault.owner):
            raise gl.vm.UserError("only the vault owner can veto")
        if vault.state != STATE_EXECUTABLE:
            raise gl.vm.UserError("vault has no executable claim")

        now = _now()
        if int(now) > self._claim_window_open(vault):
            raise gl.vm.UserError("challenge window has already closed")

        vault.state = STATE_ACTIVE
        vault.death_verified_at = u256(0)
        vault.evidence_url = ""
        vault.last_heartbeat = now
        vault.last_verdict = "owner_veto"
        self.vaults[str(vault_id)] = vault
        return {"vault_id": str(vault_id), "state": vault.state, "last_heartbeat": int(now)}

    @gl.public.write.payable
    def challenge_death(self, vault_id: str, evidence_url: str) -> dict:
        """A third party stakes exactly `min_challenge` GEN on the owner being alive.

        Upheld: stake returned plus a bounty funded once from the vault. Rejected:
        the stake joins the vault exactly once. The bounty is allocated (reserved)
        from the vault, never subtracted from `deposit` and counted again, so the
        vault pays it once."""
        vault = self._vault_or_raise(str(vault_id))
        if vault.state != STATE_EXECUTABLE:
            raise gl.vm.UserError("vault has no executable claim")

        sender = gl.message.sender_address
        if str(sender) == str(vault.owner):
            raise gl.vm.UserError("the owner must use veto_claim")
        if self.beneficiaries.get(_bkey(vault_id, sender)) is not None:
            raise gl.vm.UserError("beneficiaries cannot challenge their own claim")

        now = _now()
        if int(now) > self._claim_window_open(vault):
            raise gl.vm.UserError("challenge window has already closed")

        stake = int(gl.message.value)
        if stake != int(self.min_challenge):
            raise gl.vm.UserError("stake must equal min_challenge")

        url = _validate_url(evidence_url)
        owner_label = vault.owner_label

        def leader_fn():
            return _inspect_evidence(url, owner_label, "life")

        def validator_fn(leaders_res):
            return _consensus_validator(leaders_res, url, owner_label, "life")

        result = gl.vm.run_nondet_unsafe(leader_fn, validator_fn)
        if not _verdict_ok(result):
            reason = str(result.get("reason", "unknown")) if isinstance(result, dict) else "unknown"
            raise gl.vm.UserError("liveness verification indeterminate: " + reason[:120])

        values = result["values"]
        alive = values["confirmed"]
        confidence = _as_confidence(values.get("confidence", 0))
        reasoning = str(values.get("reasoning", ""))[:MAX_FINDING_CHARS]

        if not alive:
            vault.deposit = u256(int(vault.deposit) + stake)
            self.total_received = self.total_received + u256(stake)
            vault.challenger = str(sender)
            vault.challenger_set = True
            vault.challenge_url = url
            vault.challenge_verdict = "rejected"
            vault.challenge_at = now
            vault.last_verdict = "challenge_rejected"
            self.vaults[str(vault_id)] = vault
            return {
                "vault_id": str(vault_id),
                "state": vault.state,
                "upheld": False,
                "confidence": confidence,
                "reasoning": reasoning,
                "forfeited": stake,
                "deposit": int(vault.deposit),
            }

        bounty = int(vault.deposit) * CHALLENGER_BOUNTY_BPS // TOTAL_BPS
        if bounty > self._free(vault):
            bounty = self._free(vault)
        if bounty < 0:
            bounty = 0

        now = _now()
        vault.state = STATE_ACTIVE
        vault.death_verified_at = u256(0)
        vault.evidence_url = ""
        vault.last_heartbeat = now
        vault.challenger = str(sender)
        vault.challenger_set = True
        vault.challenge_url = url
        vault.challenge_verdict = "upheld"
        vault.challenge_at = now
        vault.last_verdict = "challenge_upheld"
        payout_id = self._open_payout(vault, sender, stake + bounty, bounty, "challenge:" + str(vault_id))
        self.vaults[str(vault_id)] = vault
        return {
            "vault_id": str(vault_id),
            "state": vault.state,
            "upheld": True,
            "confidence": confidence,
            "reasoning": reasoning,
            "refunded": stake,
            "bounty": bounty,
            "payout_id": payout_id,
        }

    # -- distribution ------------------------------------------------------

    @gl.public.write
    def claim_share(self, vault_id: str) -> dict:
        """Beneficiary claims its share once the challenge window is over.

        The last unclaimed beneficiary receives the vault's free balance, so
        rounding dust is always handed out and the vault settles to the last unit.
        """
        vault = self._vault_or_raise(str(vault_id))
        entry = self._beneficiary_or_raise(str(vault_id), gl.message.sender_address)
        if vault.state != STATE_EXECUTABLE:
            raise gl.vm.UserError("vault is not payable")
        if entry.renounced:
            raise gl.vm.UserError("share was renounced")
        if entry.claimed:
            raise gl.vm.UserError("share already claimed")
        if int(_now()) <= self._claim_window_open(vault):
            raise gl.vm.UserError("challenge window is still open")

        free = self._free(vault)
        if free <= 0:
            raise gl.vm.UserError("nothing left to distribute")

        if self._unclaimed_count(vault) == 1:
            payout = free
        else:
            payout = int(vault.deposit) * int(entry.share_bps) // TOTAL_BPS
            if payout > free:
                payout = free
        if payout <= 0:
            raise gl.vm.UserError("nothing left to distribute")

        entry.claimed = True
        entry.allocated = u256(payout)
        payout_id = self._open_payout(vault, entry.account, payout, payout, "share:" + str(vault_id))
        self.beneficiaries[_bkey(vault_id, entry.account)] = entry
        return {
            "vault_id": str(vault_id),
            "beneficiary": str(entry.account),
            "allocated": payout,
            "payout_id": payout_id,
            "share_bps": int(entry.share_bps),
            "state": vault.state,
        }

    @gl.public.write
    def cancel_vault(self, vault_id: str) -> dict:
        """Owner withdraws a vault that has never started paying out.

        Draft and active vaults qualify, and so does an executable claim that
        has no payout in flight (for example after the last beneficiary disowned
        its transfer): nothing has been delivered, so the owner keeps the funds
        and the claim is voided instead of leaving the deposit stranded."""
        vault = self._vault_or_raise(str(vault_id))
        if str(gl.message.sender_address) != str(vault.owner):
            raise gl.vm.UserError("only the vault owner can cancel")
        if (vault.state != STATE_DRAFT and vault.state != STATE_ACTIVE
                and vault.state != STATE_EXECUTABLE):
            raise gl.vm.UserError("vault cannot be cancelled in its current state")
        if int(vault.allocated) != 0 or int(vault.pending) != 0:
            raise gl.vm.UserError("vault already has payouts in flight")

        refund = self._free(vault)
        if refund <= 0:
            raise gl.vm.UserError("nothing left to refund")

        vault.state = STATE_CANCELLED
        vault.last_verdict = "owner_cancelled"
        payout_id = self._open_payout(vault, vault.owner, refund, refund, "refund:" + str(vault_id))
        self.vaults[str(vault_id)] = vault
        return {"vault_id": str(vault_id), "state": vault.state, "refunded": refund, "payout_id": payout_id}

    # -- payout reconciliation (two phases, never re-emitted) ---------------

    @gl.public.write
    def confirm_payout(self, payout_id: str) -> dict:
        """Deliver the reserved transfer exactly once, then mark it delivered.

        The emission and the delivered marker live in the same transaction: if
        the transfer fails the call reverts, the payout stays pending and the
        recipient may retry. A delivered payout is never emitted again."""
        payout = self._payout_or_raise(str(payout_id))
        if str(gl.message.sender_address) != str(payout.recipient):
            raise gl.vm.UserError("only the payout recipient can confirm it")
        if payout.status == PAYOUT_DELIVERED:
            raise gl.vm.UserError("payout already delivered")
        if payout.status == PAYOUT_FAILED:
            raise gl.vm.UserError("payout was disowned")

        vault = self.vaults.get(str(payout.vault_id))
        if vault is None:
            raise gl.vm.UserError("unknown payout vault")
        _EOA(payout.recipient).emit_transfer(value=u256(int(payout.amount)))
        now = _now()
        payout.status = PAYOUT_DELIVERED
        payout.settled_at = now
        self.payouts[str(payout_id)] = payout

        vault.pending = u256(int(vault.pending) - int(payout.vault_part))
        vault.paid_out = u256(int(vault.paid_out) + int(payout.vault_part))

        reason = payout.reason
        if reason.startswith("share:"):
            entry = self.beneficiaries.get(_bkey(payout.vault_id, payout.recipient))
            if entry is not None:
                entry.paid = u256(int(entry.paid) + int(payout.amount))
                self.beneficiaries[_bkey(payout.vault_id, payout.recipient)] = entry
            if (vault.state == STATE_EXECUTABLE
                    and int(vault.pending) == 0
                    and int(vault.allocated) == int(vault.deposit)):
                vault.state = STATE_SETTLED
                vault.last_verdict = "settled"
        self.vaults[str(payout.vault_id)] = vault

        return {
            "payout_id": str(payout_id),
            "status": payout.status,
            "amount": int(payout.amount),
            "recipient": str(payout.recipient),
            "vault_state": vault.state,
        }

    @gl.public.write
    def disown_payout(self, payout_id: str) -> dict:
        """Recipient renounces a pending transfer it did not receive.

        This is the only recovery path: the reserved slice returns to its own
        vault (an external stake slice returns to that vault too), the share is
        never re-opened and never re-emitted. Recovery at the fund level, at the
        cost of the recipient's own claim."""
        payout = self._payout_or_raise(str(payout_id))
        if str(gl.message.sender_address) != str(payout.recipient):
            raise gl.vm.UserError("only the payout recipient can disown it")
        if payout.status == PAYOUT_DELIVERED:
            raise gl.vm.UserError("payout already delivered")
        if payout.status == PAYOUT_FAILED:
            raise gl.vm.UserError("payout was disowned")

        vault = self.vaults.get(str(payout.vault_id))
        if vault is None:
            raise gl.vm.UserError("unknown payout vault")

        extra = int(payout.amount) - int(payout.vault_part)
        vault.pending = u256(int(vault.pending) - int(payout.vault_part))
        vault.allocated = u256(int(vault.allocated) - int(payout.vault_part))
        if extra > 0:
            vault.deposit = u256(int(vault.deposit) + extra)

        reason = payout.reason
        if reason.startswith("share:"):
            entry = self.beneficiaries.get(_bkey(payout.vault_id, payout.recipient))
            if entry is not None:
                entry.renounced = True
                entry.claimed = True
                self.beneficiaries[_bkey(payout.vault_id, payout.recipient)] = entry
        self.vaults[str(payout.vault_id)] = vault

        payout.status = PAYOUT_FAILED
        payout.settled_at = _now()
        self.payouts[str(payout_id)] = payout
        return {
            "payout_id": str(payout_id),
            "status": payout.status,
            "refunded_to_vault": int(payout.vault_part),
            "vault_free": self._free(vault),
        }

    @gl.public.write
    def retry_payout(self, payout_id: str) -> dict:
        """Deprecated, and intentionally impossible. Kept so old callers fail closed."""
        self._payout_or_raise(str(payout_id))
        raise gl.vm.UserError("transfers are never re-emitted: confirm_payout commits a delivered payout or disown_payout returns the reserved funds to the vault")

    # -- views -------------------------------------------------------------

    @gl.public.view
    def get_payout_count(self) -> u256:
        return self.payout_count

    @gl.public.view
    def get_payout(self, payout_id: str) -> dict:
        payout = self.payouts.get(str(payout_id))
        if payout is None:
            return {}
        return {
            "payout_id": payout.payout_id,
            "vault_id": payout.vault_id,
            "recipient": str(payout.recipient),
            "amount": int(payout.amount),
            "vault_part": int(payout.vault_part),
            "reason": payout.reason,
            "status": payout.status,
            "created_at": int(payout.created_at),
            "settled_at": int(payout.settled_at),
        }

    @gl.public.view
    def get_vault_count(self) -> u256:
        return self.vault_count

    @gl.public.view
    def get_vault(self, vault_id: str) -> dict:
        vault = self.vaults.get(str(vault_id))
        if vault is None:
            return {}
        pending = int(vault.pending)
        return {
            "vault_id": vault.vault_id,
            "owner": str(vault.owner),
            "owner_label": vault.owner_label,
            "state": vault.state,
            "heartbeat_seconds": int(vault.heartbeat_seconds),
            "grace_seconds": int(vault.grace_seconds),
            "challenge_seconds": int(vault.challenge_seconds),
            "created_at": int(vault.created_at),
            "activated_at": int(vault.activated_at),
            "last_heartbeat": int(vault.last_heartbeat),
            "death_verified_at": int(vault.death_verified_at),
            "evidence_url": vault.evidence_url,
            "last_verdict": vault.last_verdict,
            "marker_found": vault.last_marker_found,
            "confidence": int(vault.last_confidence),
            "evidence_excerpt": vault.last_excerpt,
            "deposit": int(vault.deposit),
            "allocated": int(vault.allocated),
            "pending": pending,
            "paid_out": int(vault.paid_out),
            "free": int(vault.deposit) - int(vault.allocated),
            "beneficiary_count": int(vault.beneficiary_count),
            "share_total": int(vault.share_total),
            "death_attempts": int(vault.death_attempts),
            "payout_count": int(vault.payout_count),
            "challenger": str(vault.challenger) if vault.challenger_set else "",
            "challenge_url": vault.challenge_url,
            "challenge_verdict": vault.challenge_verdict,
            "challenge_at": int(vault.challenge_at),
            "claims_open_at": self._claim_window_open(vault) if int(vault.death_verified_at) > 0 else 0,
        }

    @gl.public.view
    def get_beneficiary(self, vault_id: str, account: str) -> dict:
        entry = self.beneficiaries.get(_bkey(vault_id, account))
        if entry is None:
            return {}
        return {
            "vault_id": entry.vault_id,
            "account": str(entry.account),
            "label": entry.label,
            "share_bps": int(entry.share_bps),
            "claimed": entry.claimed,
            "allocated": int(entry.allocated),
            "paid": int(entry.paid),
            "renounced": entry.renounced,
        }

    @gl.public.view
    def get_claimable_share(self, vault_id: str, account: str) -> u256:
        vault = self.vaults.get(str(vault_id))
        if vault is None:
            return u256(0)
        entry = self.beneficiaries.get(_bkey(vault_id, account))
        if entry is None or entry.claimed or entry.renounced:
            return u256(0)
        if vault.state != STATE_EXECUTABLE:
            return u256(0)
        if int(_now()) <= self._claim_window_open(vault):
            return u256(0)
        free = self._free(vault)
        if free <= 0:
            return u256(0)
        if self._unclaimed_count(vault) == 1:
            return u256(free)
        payout = int(vault.deposit) * int(entry.share_bps) // TOTAL_BPS
        if payout > free:
            payout = free
        if payout <= 0:
            return u256(0)
        return u256(payout)

    @gl.public.view
    def is_claim_eligible(self, vault_id: str) -> bool:
        vault = self.vaults.get(str(vault_id))
        if vault is None:
            return False
        return vault.state == STATE_EXECUTABLE and int(_now()) > self._claim_window_open(vault)

    @gl.public.view
    def get_accounting(self) -> dict:
        received = int(self.total_received)
        allocated = 0
        pending = 0
        paid = 0
        free = 0
        for i in range(int(self.vault_count)):
            vault_id = self.vault_keys.get(str(i))
            if vault_id is None:
                continue
            vault = self.vaults.get(str(vault_id))
            if vault is None:
                continue
            allocated += int(vault.allocated)
            pending += int(vault.pending)
            paid += int(vault.paid_out)
            free += int(vault.deposit) - int(vault.allocated)
        return {
            "received": received,
            "allocated": allocated,
            "pending": pending,
            "paid": paid,
            "free": free,
            "balanced": received == allocated + free and allocated == pending + paid,
        }

    @gl.public.view
    def get_constants(self) -> dict:
        return {
            "TOTAL_BPS": TOTAL_BPS,
            "MIN_SHARE_BPS": MIN_SHARE_BPS,
            "MAX_BENEFICIARIES": MAX_BENEFICIARIES,
            "CHALLENGER_BOUNTY_BPS": CHALLENGER_BOUNTY_BPS,
            "CONFIDENCE_TOLERANCE": CONFIDENCE_TOLERANCE,
            "MIN_ABSENCE_CONFIDENCE": MIN_ABSENCE_CONFIDENCE,
            "MAX_LABEL_CHARS": MAX_LABEL_CHARS,
            "MAX_URL_CHARS": MAX_URL_CHARS,
            "min_deposit": int(self.min_deposit),
            "min_heartbeat_seconds": int(self.min_heartbeat_seconds),
            "min_challenge": int(self.min_challenge),
        }


@gl.evm.contract_interface
class _EOA:
    class View:
        pass

    class Write:
        pass


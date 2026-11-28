# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }
"""
HeirloomVault - a dead-man's-switch inheritance vault with AI-adjudicated
death claims, a live-owner veto, and an adversarial challenge round.

PROBLEM
-------
Crypto inheritance is broken in both directions. Give a lawyer the seed phrase
and you have handed over the keys today. Give nobody anything and the estate is
lost forever. Naive "dead man's switch" contracts can be triggered by anyone
who notices a missed heartbeat, and they have no way to tell a real death from
a stale key, a lost laptop, or a malicious heir.

HeirloomVault makes the switch *contestable*:

  1. The owner funds a vault and lists beneficiaries with basis-point shares
     that must add up to exactly 100%.
  2. The owner (or an automated keeper) pings heartbeat() inside the liveness
     interval. Missing it only makes the vault *claimable*, never distributed.
  3. A beneficiary may open_claim() with a public evidence URL. GenLayer
     validators independently fetch that page and agree on whether it reports
     the owner's death. A failed claim costs the estate nothing and can be
     retried.
  4. After a confirmed death the vault enters a challenge window:
       - the owner can veto_claim() with a heartbeat, which cancels a false or
         premature claim outright (only the key holder can do this);
       - any unrelated party can challenge_death() with a staked liveness
         objection. If the objection is upheld the challenger is refunded plus
         a bounty from the vault and the vault returns to "active".
  5. Once the challenge window closes, beneficiaries claim their exact share.
     The vault settles when the last share is paid.

SECURITY MODEL
--------------
- Shares are validated to sum to 10_000 bps before activation, so the vault can
  never over- or under-distribute.
- Only the owner can add beneficiaries, activate, heartbeat, veto or cancel.
- Only registered beneficiaries can open claims or claim shares; challengers
  must be unrelated third parties (an heir cannot challenge their own claim).
- The AI reads one URL and reports a boolean plus a quote; the contract checks
  the shape, validators re-fetch the same URL and must agree on the boolean,
  and a claim that fails consensus reverts instead of silently paying out.
- Claims are only payable after the challenge window, so no payout can race a
  veto or a successful objection.
- Accounting uses a per-vault deposit counter and a distributed counter; every
  transfer is bounded by deposit - distributed.

API
---
write : create_vault, add_beneficiary, activate_vault, heartbeat, deposit_more,
        open_claim, veto_claim, challenge_death, claim_share, cancel_vault
view  : get_vault, get_beneficiary, get_claimable_share, is_claim_eligible,
        get_vault_count, get_constants
"""

from genlayer import *

import json


# --- Tunables -------------------------------------------------------------

TOTAL_BPS = 10000
MIN_SHARE_BPS = 100
MAX_BENEFICIARIES = 16
MAX_LABEL_CHARS = 80
MAX_URL_CHARS = 300
MAX_SOURCE_BODY_CHARS = 6000
CHALLENGER_BOUNTY_BPS = 500
CONFIDENCE_TOLERANCE = 25
RETRY_DELAY_SECONDS = 30        # cooldown before a bounced payout may be retried
MAX_PAYOUT_ATTEMPTS = 3         # bounded retries per obligation

PAYOUT_PENDING = "pending"
PAYOUT_DELIVERED = "delivered"

STATE_DRAFT = "draft"
STATE_ACTIVE = "active"
STATE_EXECUTABLE = "executable"
STATE_SETTLED = "settled"
STATE_CANCELLED = "cancelled"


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
    last_heartbeat: u256
    created_at: u256
    activated_at: u256
    death_verified_at: u256
    evidence_url: str
    deposit: u256
    distributed: u256
    beneficiary_count: u256
    share_total: u256
    death_attempts: u256
    last_verdict: str
    pending: u256
    paid_out: u256
    challenger: str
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
        self.last_heartbeat = now
        self.created_at = now
        self.activated_at = u256(0)
        self.death_verified_at = u256(0)
        self.evidence_url = ""
        self.deposit = deposit
        self.distributed = u256(0)
        self.beneficiary_count = u256(0)
        self.share_total = u256(0)
        self.death_attempts = u256(0)
        self.last_verdict = ""
        self.pending = u256(0)
        self.paid_out = u256(0)
        self.challenger = ""
        self.challenge_url = ""
        self.challenge_verdict = ""
        self.challenge_at = u256(0)


@allow_storage
class Beneficiary:
    vault_id: str
    account: Address
    share_bps: u256
    claimed: bool
    allocated: u256
    paid: u256

    def __init__(self, vault_id: str, account: Address, share_bps: u256):
        self.vault_id = vault_id
        self.account = account
        self.share_bps = share_bps
        self.claimed = False
        self.allocated = u256(0)
        self.paid = u256(0)


@allow_storage
class Payout:
    """A recoverable outbound obligation.

    pending_part is the slice that came out of the vault's own deposit, so a
    confirmed challenge payout only releases the bounty from vault accounting
    while the challenger's returned stake stays outside it.
    """
    payout_id: str
    vault_id: str
    recipient: Address
    amount: u256
    pending_part: u256
    reason: str
    status: str
    attempts: u256
    created_at: u256
    last_attempt_at: u256

    def __init__(self, payout_id: str, vault_id: str, recipient: Address, amount: u256,
                 pending_part: u256, reason: str, now: u256):
        self.payout_id = payout_id
        self.vault_id = vault_id
        self.recipient = recipient
        self.amount = amount
        self.pending_part = pending_part
        self.reason = reason
        self.status = PAYOUT_PENDING
        self.attempts = u256(1)
        self.created_at = now
        self.last_attempt_at = now


# --- Deterministic helpers ------------------------------------------------

def _now() -> u256:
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


def _strip_html(raw: str) -> str:
    out = []
    in_tag = False
    for ch in raw:
        if ch == "<":
            in_tag = True
            out.append(" ")
        elif ch == ">":
            in_tag = False
            out.append(" ")
        elif not in_tag:
            out.append(ch)
    text = "".join(out)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    text = text.replace("&lt;", "<").replace("&gt;", ">")
    text = text.replace("&quot;", '"').replace("&#39;", "'")
    return " ".join(text.split())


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


# --- Nondeterministic pipeline -------------------------------------------

def _inspect_evidence(evidence_url: str, owner_label: str, mode: str) -> dict:
    """Fetch the evidence page and ask the model for a single boolean verdict.

    mode = "death": the page must establish that the owner died.
    mode = "life" : the page must establish that the owner is alive.

    Runs identically on the leader and on every validator inside the nondet
    block; returns {"ok": True, "values": {...}} or {"ok": False, "reason": ...}.
    """
    try:
        response = gl.nondet.web.get(evidence_url)
        body = response.body.decode("utf-8")
    except Exception as exc:
        return {"ok": False, "reason": "fetch_failed: " + str(exc)[:160]}

    if len(body.strip()) == 0:
        return {"ok": False, "reason": "empty_document"}

    text = _strip_html(body)

    if mode == "death":
        instruction = (
            "Decide whether this page clearly reports that the following person "
            "is deceased: " + owner_label + ".\n"
            "Report confirmed = true only when the page states the person has died "
            "(obituary, death notice, 'died', 'assassinated', past-tense life dates). "
            "Report false when the page is about someone else, is ambiguous, or only "
            "discusses death in general."
        )
    else:
        instruction = (
            "Decide whether this page shows that the following person is alive: "
            + owner_label + ".\n"
            "Report confirmed = true only when the page presents the person as alive "
            "or currently active (present-tense biography, recent activity, no death "
            "reported). Report false when the page reports a death or says nothing "
            "about this person."
        )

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
    reasoning = str(payload.get("reasoning", ""))[:400]

    # A positive verdict must be backed by a quote drawn from the page.
    if confirmed:
        quote = " ".join(excerpt.lower().split())
        if len(quote) < 8 or quote not in " ".join(text.lower().split()):
            confirmed = False
            reasoning = (reasoning + " [unquoted verdict rejected]")[:400]

    return {
        "ok": True,
        "values": {
            "confirmed": confirmed,
            "confidence": confidence,
            "excerpt": excerpt,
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
    vault_count: u256
    payout_count: u256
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

    def _claim_window_open(self, vault: Vault) -> int:
        return int(vault.death_verified_at) + int(vault.challenge_seconds)

    def _payout_or_raise(self, payout_id: str) -> Payout:
        payout = self.payouts.get(str(payout_id))
        if payout is None:
            raise gl.vm.UserError("unknown payout_id")
        return payout

    def _open_payout(self, vault: Vault, recipient: Address, amount: int, pending_part: int, reason: str) -> str:
        """Create a pending obligation, emit the first transfer, and keep the
        obligation open until the recipient confirms delivery."""
        payout_id = str(int(self.payout_count))
        payout = Payout(
            payout_id, vault.vault_id, recipient,
            u256(int(amount)), u256(int(pending_part)), reason, _now(),
        )
        self.payouts[payout_id] = payout
        self.payout_count = self.payout_count + u256(1)
        if int(pending_part) > 0:
            vault.pending = u256(int(vault.pending) + int(pending_part))
        _EOA(recipient).emit_transfer(value=u256(int(amount)))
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
        """Create a vault funded with the attached GEN. Beneficiaries are added
        while the vault is still a draft."""
        label = " ".join(str(owner_label).split())
        if len(label) < 1 or len(label) > MAX_LABEL_CHARS:
            raise gl.vm.UserError("owner_label length out of range")

        heartbeat = int(heartbeat_seconds)
        if heartbeat < int(self.min_heartbeat_seconds):
            raise gl.vm.UserError("heartbeat_seconds below the minimum")

        grace = int(grace_seconds)
        if grace < 0:
            raise gl.vm.UserError("grace_seconds cannot be negative")

        challenge = int(challenge_seconds)
        if challenge < 1:
            raise gl.vm.UserError("challenge_seconds must be positive")

        value = int(gl.message.value)
        if value < int(self.min_deposit):
            raise gl.vm.UserError("deposit below the minimum")

        sender = gl.message.sender_address
        vault_id = str(int(self.vault_count))
        vault = Vault(
            vault_id, sender, label,
            u256(heartbeat), u256(grace), u256(challenge), u256(value), _now(),
        )
        self.vaults[vault_id] = vault
        self.vault_count = self.vault_count + u256(1)
        return {
            "vault_id": vault_id,
            "owner": str(sender),
            "deposit": value,
            "state": vault.state,
            "heartbeat_seconds": heartbeat,
            "grace_seconds": grace,
            "challenge_seconds": challenge,
        }

    @gl.public.write
    def add_beneficiary(self, vault_id: str, account: Address, share_bps: int) -> dict:
        """Owner adds a beneficiary while the vault is a draft."""
        vault = self._vault_or_raise(str(vault_id))
        if str(gl.message.sender_address) != str(vault.owner):
            raise gl.vm.UserError("only the vault owner can add beneficiaries")
        if vault.state != STATE_DRAFT:
            raise gl.vm.UserError("beneficiaries can only be added to a draft vault")

        account = _coerce_address(account)
        if str(account) == str(vault.owner):
            raise gl.vm.UserError("the owner cannot be a beneficiary")

        share = int(share_bps)
        if share < MIN_SHARE_BPS:
            raise gl.vm.UserError("share_bps below the minimum")
        if int(vault.share_total) + share > TOTAL_BPS:
            raise gl.vm.UserError("total shares would exceed 100%")
        if self.beneficiaries.get(_bkey(vault_id, account)) is not None:
            raise gl.vm.UserError("beneficiary already registered")
        if int(vault.beneficiary_count) >= MAX_BENEFICIARIES:
            raise gl.vm.UserError("beneficiary limit reached")

        entry = Beneficiary(str(vault_id), account, u256(share))
        self.beneficiaries[_bkey(vault_id, account)] = entry
        vault.beneficiary_count = vault.beneficiary_count + u256(1)
        vault.share_total = u256(int(vault.share_total) + share)
        self.vaults[str(vault_id)] = vault
        return {
            "vault_id": str(vault_id),
            "beneficiary": str(account),
            "share_bps": share,
            "share_total": int(vault.share_total),
        }

    @gl.public.write
    def activate_vault(self, vault_id: str) -> dict:
        """Owner arms the dead-man's switch once shares total exactly 100%."""
        vault = self._vault_or_raise(str(vault_id))
        if str(gl.message.sender_address) != str(vault.owner):
            raise gl.vm.UserError("only the vault owner can activate")
        if vault.state != STATE_DRAFT:
            raise gl.vm.UserError("vault is not a draft")
        if int(vault.beneficiary_count) < 1:
            raise gl.vm.UserError("add at least one beneficiary first")
        if int(vault.share_total) != TOTAL_BPS:
            raise gl.vm.UserError("beneficiary shares must total 100%")

        now = _now()
        vault.state = STATE_ACTIVE
        vault.activated_at = now
        vault.last_heartbeat = now
        self.vaults[str(vault_id)] = vault
        return {
            "vault_id": str(vault_id),
            "state": vault.state,
            "claimable_after": int(now) + int(vault.heartbeat_seconds) + int(vault.grace_seconds),
        }

    @gl.public.write
    def heartbeat(self, vault_id: str) -> dict:
        """Owner proves it is still in control; resets the liveness timer."""
        vault = self._vault_or_raise(str(vault_id))
        if str(gl.message.sender_address) != str(vault.owner):
            raise gl.vm.UserError("only the vault owner can heartbeat")
        if vault.state != STATE_ACTIVE:
            raise gl.vm.UserError("vault is not active")

        now = _now()
        vault.last_heartbeat = now
        self.vaults[str(vault_id)] = vault
        return {
            "vault_id": str(vault_id),
            "last_heartbeat": int(now),
            "claimable_after": int(now) + int(vault.heartbeat_seconds) + int(vault.grace_seconds),
        }

    @gl.public.write.payable
    def deposit_more(self, vault_id: str) -> dict:
        """Owner tops up an active vault."""
        vault = self._vault_or_raise(str(vault_id))
        if str(gl.message.sender_address) != str(vault.owner):
            raise gl.vm.UserError("only the vault owner can top up")
        if vault.state != STATE_ACTIVE:
            raise gl.vm.UserError("vault is not active")
        value = int(gl.message.value)
        if value <= 0:
            raise gl.vm.UserError("send a positive amount")

        vault.deposit = u256(int(vault.deposit) + value)
        self.vaults[str(vault_id)] = vault
        return {"vault_id": str(vault_id), "deposit": int(vault.deposit)}

    # -- death claim -------------------------------------------------------

    @gl.public.write
    def open_claim(self, vault_id: str, evidence_url: str) -> dict:
        """Beneficiary opens a death claim backed by a public evidence URL.

        The AI only proposes a verdict; validators independently re-fetch the
        same URL and must agree on the boolean and the confidence band.
        """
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
            raise gl.vm.UserError("death verification indeterminate: validators disagreed")

        values = result["values"]
        confirmed = values["confirmed"]
        if not isinstance(confirmed, bool):
            raise gl.vm.UserError("invalid confirmed flag")

        confidence = _as_confidence(values.get("confidence", 0))
        excerpt = str(values.get("excerpt", ""))[:300]
        reasoning = str(values.get("reasoning", ""))[:400]

        vault.death_attempts = vault.death_attempts + u256(1)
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
        """The owner cancels a false or premature death claim with a heartbeat.
        Only the holder of the owner key can do this."""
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
        return {
            "vault_id": str(vault_id),
            "state": vault.state,
            "last_heartbeat": int(now),
        }

    @gl.public.write.payable
    def challenge_death(self, vault_id: str, evidence_url: str) -> dict:
        """Unrelated third party stakes a liveness objection against a confirmed
        death claim. Upheld: stake refunded + bounty. Rejected: stake joins the
        vault for the beneficiaries."""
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
        if stake < int(self.min_challenge):
            raise gl.vm.UserError("stake below the minimum challenge")

        url = _validate_url(evidence_url)
        owner_label = vault.owner_label

        def leader_fn():
            return _inspect_evidence(url, owner_label, "life")

        def validator_fn(leaders_res):
            return _consensus_validator(leaders_res, url, owner_label, "life")

        result = gl.vm.run_nondet_unsafe(leader_fn, validator_fn)
        if not _verdict_ok(result):
            raise gl.vm.UserError("liveness verification indeterminate: validators disagreed")

        values = result["values"]
        alive = values["confirmed"]
        if not isinstance(alive, bool):
            raise gl.vm.UserError("invalid confirmed flag")

        confidence = _as_confidence(values.get("confidence", 0))
        reasoning = str(values.get("reasoning", ""))[:400]

        if not alive:
            vault.deposit = u256(int(vault.deposit) + stake)
            vault.challenger = str(sender)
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
            }

        bounty = int(vault.deposit) * CHALLENGER_BOUNTY_BPS // TOTAL_BPS
        free = int(vault.deposit) - int(vault.distributed)
        if bounty > free:
            bounty = free

        vault.deposit = u256(int(vault.deposit) - bounty)
        vault.distributed = u256(int(vault.distributed) + bounty)
        vault.challenger = str(sender)
        vault.challenge_url = url
        vault.challenge_verdict = "upheld"
        vault.challenge_at = now
        vault.state = STATE_ACTIVE
        vault.death_verified_at = u256(0)
        vault.evidence_url = ""
        vault.last_heartbeat = now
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
        """Beneficiary claims its basis-point share after the challenge window."""
        vault = self._vault_or_raise(str(vault_id))
        entry = self._beneficiary_or_raise(str(vault_id), gl.message.sender_address)
        if vault.state != STATE_EXECUTABLE:
            raise gl.vm.UserError("vault is not payable")
        if entry.claimed:
            raise gl.vm.UserError("share already claimed")
        if int(_now()) < self._claim_window_open(vault):
            raise gl.vm.UserError("challenge window is still open")

        free = int(vault.deposit) - int(vault.distributed)
        payout = int(vault.deposit) * int(entry.share_bps) // TOTAL_BPS
        if int(vault.distributed) + payout >= int(vault.deposit):
            payout = free
        if payout > free:
            payout = free
        if payout <= 0:
            raise gl.vm.UserError("nothing left to distribute")

        entry.claimed = True
        entry.allocated = u256(payout)
        self.beneficiaries[_bkey(vault_id, entry.account)] = entry

        vault.distributed = u256(int(vault.distributed) + payout)
        payout_id = self._open_payout(vault, entry.account, payout, payout, "share:" + str(vault_id))
        self.vaults[str(vault_id)] = vault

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
        """Owner withdraws an unclaimed vault (draft or active only)."""
        vault = self._vault_or_raise(str(vault_id))
        if str(gl.message.sender_address) != str(vault.owner):
            raise gl.vm.UserError("only the vault owner can cancel")
        if vault.state != STATE_DRAFT and vault.state != STATE_ACTIVE:
            raise gl.vm.UserError("vault cannot be cancelled in its current state")

        refund = int(vault.deposit) - int(vault.distributed)
        if refund <= 0:
            raise gl.vm.UserError("nothing left to refund")

        vault.deposit = u256(int(vault.deposit) - refund)
        vault.distributed = u256(int(vault.distributed) + refund)
        vault.state = STATE_CANCELLED
        vault.last_verdict = "owner_cancelled"
        payout_id = self._open_payout(vault, vault.owner, refund, refund, "refund:" + str(vault_id))
        self.vaults[str(vault_id)] = vault

        return {
            "vault_id": str(vault_id),
            "state": vault.state,
            "refunded": refund,
            "payout_id": payout_id,
        }

    # -- payout reconciliation ---------------------------------------------

    @gl.public.write
    def confirm_payout(self, payout_id: str) -> dict:
        """Recipient acknowledges delivery of an obligation.

        Claims, refunds and challenge payouts stay pending until this call, so a
        bounced child transfer can never be recorded as paid.
        """
        payout = self._payout_or_raise(str(payout_id))
        if str(gl.message.sender_address) != str(payout.recipient):
            raise gl.vm.UserError("only the payout recipient can confirm it")
        if payout.status != PAYOUT_PENDING:
            raise gl.vm.UserError("payout already delivered")

        payout.status = PAYOUT_DELIVERED
        self.payouts[str(payout_id)] = payout

        vault = self.vaults.get(str(payout.vault_id))
        if vault is not None:
            vault.pending = u256(int(vault.pending) - int(payout.pending_part))
            vault.paid_out = u256(int(vault.paid_out) + int(payout.amount))

            reason = payout.reason
            if reason.startswith("share:"):
                entry = self.beneficiaries.get(_bkey(payout.vault_id, payout.recipient))
                if entry is not None and int(entry.allocated) >= int(payout.amount):
                    entry.paid = u256(int(entry.paid) + int(payout.amount))
                    self.beneficiaries[_bkey(payout.vault_id, payout.recipient)] = entry
                if (vault.state == STATE_EXECUTABLE
                        and int(vault.distributed) >= int(vault.deposit)
                        and int(vault.pending) == 0):
                    vault.state = STATE_SETTLED
            self.vaults[str(payout.vault_id)] = vault

        return {
            "payout_id": str(payout_id),
            "status": payout.status,
            "amount": int(payout.amount),
            "recipient": str(payout.recipient),
            "vault_state": vault.state if vault is not None else "",
        }

    @gl.public.write
    def retry_payout(self, payout_id: str) -> dict:
        """Re-emit a transfer that never arrived: recipient only, one attempt per
        cooldown, bounded by MAX_PAYOUT_ATTEMPTS."""
        payout = self._payout_or_raise(str(payout_id))
        if str(gl.message.sender_address) != str(payout.recipient):
            raise gl.vm.UserError("only the payout recipient can retry it")
        if payout.status != PAYOUT_PENDING:
            raise gl.vm.UserError("payout already delivered")
        if int(payout.attempts) >= MAX_PAYOUT_ATTEMPTS:
            raise gl.vm.UserError("payout retry limit reached")
        now = _now()
        if int(now) < int(payout.last_attempt_at) + RETRY_DELAY_SECONDS:
            raise gl.vm.UserError("payout retry cooldown has not elapsed")

        payout.attempts = payout.attempts + u256(1)
        payout.last_attempt_at = now
        self.payouts[str(payout_id)] = payout
        _EOA(payout.recipient).emit_transfer(value=payout.amount)
        return {
            "payout_id": str(payout_id),
            "attempts": int(payout.attempts),
            "amount": int(payout.amount),
            "status": payout.status,
        }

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
            "pending_part": int(payout.pending_part),
            "reason": payout.reason,
            "status": payout.status,
            "attempts": int(payout.attempts),
            "created_at": int(payout.created_at),
            "last_attempt_at": int(payout.last_attempt_at),
        }

    @gl.public.view
    def get_vault_count(self) -> u256:
        return self.vault_count

    @gl.public.view
    def get_constants(self) -> dict:
        return {
            "min_deposit": int(self.min_deposit),
            "min_heartbeat_seconds": int(self.min_heartbeat_seconds),
            "min_challenge": int(self.min_challenge),
            "total_bps": TOTAL_BPS,
            "min_share_bps": MIN_SHARE_BPS,
            "max_beneficiaries": MAX_BENEFICIARIES,
            "challenger_bounty_bps": CHALLENGER_BOUNTY_BPS,
            "confidence_tolerance": CONFIDENCE_TOLERANCE,
            "retry_delay_seconds": RETRY_DELAY_SECONDS,
            "max_payout_attempts": MAX_PAYOUT_ATTEMPTS,
        }

    @gl.public.view
    def get_vault(self, vault_id: str) -> dict:
        vault = self.vaults.get(str(vault_id))
        if vault is None:
            return {}
        return {
            "vault_id": vault.vault_id,
            "owner": str(vault.owner),
            "owner_label": vault.owner_label,
            "state": vault.state,
            "heartbeat_seconds": int(vault.heartbeat_seconds),
            "grace_seconds": int(vault.grace_seconds),
            "challenge_seconds": int(vault.challenge_seconds),
            "last_heartbeat": int(vault.last_heartbeat),
            "created_at": int(vault.created_at),
            "activated_at": int(vault.activated_at),
            "death_verified_at": int(vault.death_verified_at),
            "evidence_url": vault.evidence_url,
            "deposit": int(vault.deposit),
            "distributed": int(vault.distributed),
            "free": int(vault.deposit) - int(vault.distributed),
            "beneficiary_count": int(vault.beneficiary_count),
            "share_total": int(vault.share_total),
            "death_attempts": int(vault.death_attempts),
            "last_verdict": vault.last_verdict,
            "pending": int(vault.pending),
            "paid_out": int(vault.paid_out),
            "challenger": vault.challenger,
            "challenge_url": vault.challenge_url,
            "challenge_verdict": vault.challenge_verdict,
            "challenge_at": int(vault.challenge_at),
        }

    @gl.public.view
    def get_beneficiary(self, vault_id: str, account: str) -> dict:
        entry = self.beneficiaries.get(_bkey(vault_id, account))
        if entry is None:
            return {}
        return {
            "vault_id": entry.vault_id,
            "beneficiary": str(entry.account),
            "share_bps": int(entry.share_bps),
            "claimed": entry.claimed,
            "allocated": int(entry.allocated),
            "paid": int(entry.paid),
        }

    @gl.public.view
    def get_claimable_share(self, vault_id: str, account: str) -> u256:
        vault = self.vaults.get(str(vault_id))
        entry = self.beneficiaries.get(_bkey(vault_id, account))
        if vault is None or entry is None:
            return u256(0)
        if vault.state != STATE_EXECUTABLE or entry.claimed:
            return u256(0)
        if int(_now()) < self._claim_window_open(vault):
            return u256(0)
        payout = int(vault.deposit) * int(entry.share_bps) // TOTAL_BPS
        free = int(vault.deposit) - int(vault.distributed)
        if int(vault.distributed) + payout >= int(vault.deposit):
            payout = free
        if payout > free:
            payout = free
        return u256(payout)

    @gl.public.view
    def is_claim_eligible(self, vault_id: str) -> bool:
        """True once the liveness window has elapsed (a claim may be opened)."""
        vault = self.vaults.get(str(vault_id))
        if vault is None or vault.state != STATE_ACTIVE:
            return False
        eligible_at = int(vault.last_heartbeat) + int(vault.heartbeat_seconds) + int(vault.grace_seconds)
        return int(_now()) >= eligible_at


@gl.evm.contract_interface
class _EOA:
    class View:
        pass

    class Write:
        pass

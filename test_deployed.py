#!/usr/bin/env python3
"""On-chain test suite for HeirloomVault (studionet).

Covers the steward-review fixes end to end: role authenticity, one emit per
obligation (a delivered-but-unconfirmed transfer can never be retried),
disown-based failed-transfer recovery, exact deduction of a 1000-unit vault's
50-unit challenger bounty, last-beneficiary dust on a 101-unit 50/50 vault, and
mutually exclusive veto/challenge windows at the deadline.

Usage:
    python test_deployed.py
Exit code 0 = every check passed.
"""
import json
import os
import sys
import time
from pathlib import Path

from genlayer_py import create_account, create_client
from genlayer_py.chains import studionet

ROOT = Path(__file__).resolve().parent
DEPLOY_RECORD = ROOT / ".deploy_key"
ENDPOINT = os.environ.get("GENLAYER_ENDPOINT", "https://studio.genlayer.com/api")

MIN_DEPOSIT = 100
MIN_HEARTBEAT = 20
MIN_CHALLENGE = 50
HB = 20
EXAMPLE = "https://example.com"
OBITUARY = os.environ.get(
    "OBITUARY_URL",
    "https://raw.githubusercontent.com/rizqhika29/heirloom-vault/main/fixtures/obituary.html",
)
ALIVE = os.environ.get(
    "ALIVE_URL",
    "https://raw.githubusercontent.com/rizqhika29/heirloom-vault/main/fixtures/alive.html",
)
OWNER_LABEL = "John Smith"

START = time.time()
PASSED = []
FAILED = []


def find_private_key():
    raw = os.environ.get("GENLAYER_PRIVATE_KEY", "").strip()
    if raw:
        return raw, "GENLAYER_PRIVATE_KEY"
    candidates = [ROOT / ".deploy_key"]
    for parent in (ROOT.parent, ROOT.parent.parent):
        if parent.is_dir():
            candidates.extend(sorted(parent.glob("*/.deploy_key")))
    candidates.append(Path(r"E:\Contract Gen Layer\work-reward-consensus\.deploy_key"))
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        key = str(data.get("key") or data.get("private_key") or "").strip()
        if key:
            return key, str(path)
    raise SystemExit("no wallet key found")


def execution_error(receipt):
    consensus = receipt.get("consensus_data") or {}
    leader = consensus.get("leader_receipt") or []
    if isinstance(leader, list):
        leader = leader[0] if leader else {}
    if not isinstance(leader, dict):
        return ""
    for key in ("error", "stderr"):
        if leader.get(key):
            return str(leader[key])[:500]
    payload = (leader.get("result") or {}).get("payload")
    if isinstance(payload, dict):
        payload = payload.get("readable", payload)
    if payload is not None:
        return str(payload)[:500]
    return ""


def is_nonce_error(exc):
    text = str(exc).lower()
    return "noncetoolow" in text or "nonce too low" in text


class Harness:
    def __init__(self, address, client):
        self.address = address
        self.client = client
        self._fees = None

    def fees(self):
        if self._fees is not None:
            return self._fees
        estimate = self.client.estimate_transaction_fees()
        self._fees = {"distribution": estimate["distribution"], "feeValue": estimate["feeValue"]}
        return self._fees

    def read(self, function, args=None, account=None):
        return self.client.read_contract(
            address=self.address, function_name=function, args=args or [],
            account=account,
        )

    def write(self, function, args=None, value=0, account=None, expect_error=None):
        time.sleep(1.5)
        last = None
        for attempt in range(4):
            try:
                tx = self.client.write_contract(
                    address=self.address, function_name=function, args=args or [],
                    value=value, account=account, fees=self.fees(),
                )
                break
            except Exception as exc:
                last = exc
                msg = str(exc)
                transient = ("DOCTYPE" in msg or "invalid JSON" in msg or "rate limit" in msg.lower()
                             or "eth_estimateGas" in msg or "timed out" in msg.lower())
                if attempt < 3 and (is_nonce_error(exc) or transient):
                    time.sleep(60 if "rate limit" in msg.lower() else 6 + attempt * 3)
                    continue
                raise
        else:
            raise last
        last = None
        for attempt in range(4):
            try:
                receipt = self.client.wait_for_transaction_receipt(
                    transaction_hash=tx, interval=20000, retries=45,
                )
                break
            except Exception as exc:
                last = exc
                msg = str(exc)
                transient = ("DOCTYPE" in msg or "invalid JSON" in msg or "rate limit" in msg.lower()
                             or "timed out" in msg.lower())
                if attempt < 3 and transient:
                    time.sleep(60 if "rate limit" in msg.lower() else 8)
                    continue
                raise
        else:
            raise last
        outcome = receipt.get("txExecutionResultName")
        text = execution_error(receipt)
        if expect_error is not None:
            if outcome == "FINISHED_WITH_RETURN":
                raise AssertionError("expected error containing %r but call succeeded" % expect_error)
            if expect_error.lower() not in text.lower():
                raise AssertionError("expected error containing %r, got %r" % (expect_error, text))
            return {"tx": tx, "error": text}
        if outcome != "FINISHED_WITH_RETURN":
            raise AssertionError("tx failed (%s): %s" % (outcome, text))
        return {"tx": tx, "receipt": receipt}


def check(name, fn):
    try:
        detail = fn()
        PASSED.append(name)
        print("PASS  %-46s +%4ds %s" % (name, time.time() - START, detail if detail is not None else ""), flush=True)
    except Exception as exc:
        FAILED.append((name, repr(exc)))
        print("FAIL  %-46s +%4ds %s" % (name, time.time() - START, str(exc)[:300]), flush=True)


def eq(actual, expected, label=""):
    if actual != expected:
        raise AssertionError("%s expected %r, got %r" % (label, expected, actual))


def wait_until(stamp, label, extra=4):
    gap = int(stamp) + int(extra) - int(time.time())
    if gap > 0:
        print("      waiting %ds for %s ..." % (gap, label), flush=True)
        time.sleep(gap + 0.5)


def main():
    record = json.loads(DEPLOY_RECORD.read_text(encoding="utf-8"))
    address = os.environ.get("CONTRACT_ADDRESS") or record["contract_address"]
    key, source = find_private_key()
    signer = create_account(bytes.fromhex(key.removeprefix("0x")))
    client = create_client(chain=studionet, account=signer, endpoint=ENDPOINT)
    h = Harness(address, client)

    names = ["oa", "ob", "oc", "od", "oe", "oh", "oi", "og", "a1", "a2",
             "b1", "b2", "c1", "d1", "h1", "i1", "g1", "x1", "z1"]
    accounts_file = ROOT / ".suite_accounts.json"
    saved = json.loads(accounts_file.read_text(encoding="utf-8")) if accounts_file.exists() else {}
    accts = {}
    for name in names:
        accts[name] = create_account(bytes.fromhex(saved[name])) if name in saved else create_account()
    oa, ob, oc, od, oe, oh, oi, og, a1, a2, b1, b2, c1, d1, h1, i1, g1, x1, z1 = [
        accts[name] for name in names]
    accounts_file.write_text(json.dumps({n: bytes(accts[n].key).hex() for n in names}),
                             encoding="utf-8")

    print("contract :", address)
    print("deployer :", signer.address)
    print("fixtures :", OBITUARY)
    print("           ", ALIVE)
    print("roles    : a1=%s" % a1.address)
    print("           a2=%s" % a2.address)
    print("key from :", source, flush=True)

    def create(owner, amount, challenge=60, label=OWNER_LABEL, hb=HB, grace=0):
        base = int(h.read("get_vault_count"))
        h.write("create_vault", [label, hb, grace, challenge], value=amount, account=owner)
        vid = str(base)
        eq(str(h.read("get_vault_count")), str(base + 1), "vault count")
        row = h.read("get_vault", [vid])
        eq(row["deposit"], amount, "deposit")
        eq(row["owner_label"], label, "owner label")
        eq(row["state"], "draft", "state")
        return vid, row

    def add(vid, owner, account, label, bps):
        account = str(account.address) if hasattr(account, "address") else str(account)
        h.write("add_beneficiary", [vid, account, label, bps], account=owner)
        row = h.read("get_beneficiary", [vid, account])
        eq(row["share_bps"], bps, "share bps")
        eq(row["claimed"], False, "claimed")

    def state_of(vid):
        return h.read("get_vault", [vid])

    def activate(vid, owner):
        h.write("activate_vault", [vid], account=owner)
        row = state_of(vid)
        eq(row["state"], "active", "state")
        eq(row["share_total"], 10000, "share total")
        return row

    # -- views and creation validation --------------------------------------

    check("view: get_constants", lambda: eq(
        (h.read("get_constants")["MIN_SHARE_BPS"], h.read("get_constants")["CHALLENGER_BOUNTY_BPS"],
         h.read("get_constants")["min_deposit"], h.read("get_constants")["min_challenge"]),
        (100, 500, MIN_DEPOSIT, MIN_CHALLENGE)))
    check("view: get_vault_count", lambda: isinstance(h.read("get_vault_count"), int))
    check("view: get_payout_count", lambda: isinstance(h.read("get_payout_count"), int))
    check("view: unknown vault is empty", lambda: eq(h.read("get_vault", ["zzz"]), {}))
    check("view: unknown payout is empty", lambda: eq(h.read("get_payout", ["999"]), {}))
    check("view: unknown beneficiary is empty", lambda: eq(h.read("get_beneficiary", ["zzz", str(z1.address)]), {}))

    check("error: deposit below minimum", lambda: h.write(
        "create_vault", [OWNER_LABEL, HB, 0, 60], value=MIN_DEPOSIT - 1, account=oa,
        expect_error="deposit below the minimum vault size"))
    check("error: heartbeat below minimum", lambda: h.write(
        "create_vault", [OWNER_LABEL, MIN_HEARTBEAT - 1, 0, 60], value=MIN_DEPOSIT, account=oa,
        expect_error="heartbeat_seconds below the protocol minimum"))
    check("error: negative grace", lambda: h.write(
        "create_vault", [OWNER_LABEL, HB, -1, 60], value=MIN_DEPOSIT, account=oa,
        expect_error="grace_seconds must not be negative"))
    check("error: empty owner label", lambda: h.write(
        "create_vault", ["  ", HB, 0, 60], value=MIN_DEPOSIT, account=oa,
        expect_error="owner_label length out of range"))

    # -- vault A: full lifecycle, veto then deadline exclusivity -----------

    state = {}

    def setup_a():
        vid, row = create(oa, 1000, challenge=240, hb=90)
        state["a"] = vid
        h.write("add_beneficiary", [vid, str(a1.address), "Alice Heir", 6000], account=oa)
        h.write("add_beneficiary", [vid, str(a2.address), "Bob Heir", 4000], account=oa)
        row = state_of(vid)
        eq(row["share_total"], 10000, "share total")
        eq(row["beneficiary_count"], 2, "beneficiaries")
        return "vault=%s" % vid
    check("write: create vault A with two beneficiaries", setup_a)

    a = state.get("a")
    check("error: non-owner adds beneficiary", lambda: h.write(
        "add_beneficiary", [a, str(z1.address), "Zed", 100], account=z1,
        expect_error="only the vault owner can add beneficiaries"))
    check("error: duplicate beneficiary", lambda: h.write(
        "add_beneficiary", [a, str(a1.address), "Alice again", 100], account=oa,
        expect_error="beneficiary already registered"))
    check("error: owner as beneficiary", lambda: h.write(
        "add_beneficiary", [a, str(oa.address), "Owner", 100], account=oa,
        expect_error="the owner cannot be a beneficiary"))
    check("error: share below minimum", lambda: h.write(
        "add_beneficiary", [a, str(z1.address), "Tiny", 99], account=oa,
        expect_error="share below the protocol minimum"))
    check("error: shares exceed 10000 bps", lambda: h.write(
        "add_beneficiary", [a, str(z1.address), "Overflow", 100], account=oa,
        expect_error="shares would exceed 10000 bps"))
    check("error: non-owner activates vault", lambda: h.write(
        "activate_vault", [a], account=z1, expect_error="only the vault owner can activate"))
    check("write: owner activates vault A", lambda: activate(a, oa))
    check("error: beneficiary after activation", lambda: h.write(
        "add_beneficiary", [a, str(z1.address), "Late", 100], account=oa,
        expect_error="beneficiaries can only be added to a draft vault"))
    check("error: heartbeat too early", lambda: h.write(
        "heartbeat", [a], account=oa, expect_error="heartbeat too early"))
    def early_claim_g():
        vid, row = create(og, 100, challenge=60, hb=300)
        state["g"] = vid
        add(vid, og, g1, "Gina Heir", 10000)
        activate(vid, og)
        h.write("open_claim", [vid, OBITUARY], account=g1,
                expect_error="liveness window has not elapsed yet")
        eq(state_of(vid)["state"], "active", "claim rejected leaves vault active")
        return "vault=%s" % vid
    check("error: claim before liveness window (fresh vault)", early_claim_g)

    def open_a_first():
        row = state_of(a)
        wait_until(int(row["last_heartbeat"]) + int(row["heartbeat_seconds"]), "vault A liveness window")
        h.write("open_claim", [a, OBITUARY], account=a1)
        row = state_of(a)
        eq(row["state"], "executable", "state")
        eq(row["marker_found"], True, "marker found")
        eq(row["confidence"], 100, "confidence")
        eq(row["death_verified_at"] > 0, True, "death verified")
        eq(int(row["claims_open_at"]), int(row["death_verified_at"]) + int(row["challenge_seconds"]), "claims open")
        state["a_claims_1"] = int(row["claims_open_at"])
        return "claims_open_at=%s" % row["claims_open_at"]
    check("write: beneficiary opens death claim (obituary)", open_a_first)

    check("error: non-beneficiary opens claim", lambda: h.write(
        "open_claim", [a, OBITUARY], account=z1, expect_error="caller is not a beneficiary"))
    check("error: beneficiary cannot veto", lambda: h.write(
        "veto_claim", [a], account=a1, expect_error="only the vault owner can veto"))
    check("write: owner vetoes the claim", lambda: h.write("veto_claim", [a], account=oa))
    check("state: veto returns vault to active", lambda: eq(
        (state_of(a)["state"], state_of(a)["claims_open_at"], state_of(a)["death_verified_at"]),
        ("active", 0, 0)))
    check("error: veto without an executable claim", lambda: h.write(
        "veto_claim", [a], account=oa, expect_error="vault has no executable claim"))

    def open_a_second():
        row = state_of(a)
        wait_until(int(row["last_heartbeat"]) + int(row["heartbeat_seconds"]), "vault A liveness after veto")
        h.write("open_claim", [a, OBITUARY], account=a1)
        row = state_of(a)
        eq(row["state"], "executable", "state")
        eq(row["death_attempts"], 2, "death attempts")
        state["a_claims_2"] = int(row["claims_open_at"])
        return "claims_open_at=%s" % row["claims_open_at"]
    check("write: reopened death claim after veto", open_a_second)


    check("error: owner cannot challenge", lambda: h.write(
        "challenge_death", [a, ALIVE], value=MIN_CHALLENGE, account=oa,
        expect_error="the owner must use veto_claim"))
    check("error: beneficiary cannot challenge", lambda: h.write(
        "challenge_death", [a, ALIVE], value=MIN_CHALLENGE, account=a2,
        expect_error="beneficiaries cannot challenge their own claim"))

    def deadline_exclusive():
        wait_until(state["a_claims_2"], "vault A challenge deadline")
        h.write("veto_claim", [a], account=oa, expect_error="challenge window has already closed")
        h.write("challenge_death", [a, ALIVE], value=MIN_CHALLENGE, account=x1,
                expect_error="challenge window has already closed")
        row = state_of(a)
        eq(row["state"], "executable", "veto and challenge both rejected")
        eq(row["challenger"], "", "no challenger recorded")
        return "veto and challenge rejected after deadline"
    check("deadline: veto and challenge mutually exclusive", deadline_exclusive)

    def claim_a1():
        eq(int(h.read("get_claimable_share", [a, str(a1.address)])), 600)
        eq(h.read("is_claim_eligible", [a]), True)
        eq(h.read("get_beneficiary", [a, str(a1.address)])["claimed"], False)
        h.write("claim_share", [a], account=a1)
        pid = str(int(h.read("get_payout_count")) - 1)
        state["a_pid1"] = pid
        payout = h.read("get_payout", [pid])
        eq(payout["amount"], 600, "payout amount")
        eq(payout["status"], "pending", "payout status")
        row = state_of(a)
        eq(row["pending"], 600, "vault pending")
        eq(row["allocated"], 600, "vault allocated tracks the reservation")
        eq(h.read("get_beneficiary", [a, str(a1.address)])["claimed"], True)
        return "payout=%s amount=600" % pid
    check("write: first beneficiary claims 600 of 1000", claim_a1)

    check("error: duplicate claim", lambda: h.write(
        "claim_share", [a], account=a1, expect_error="share already claimed"))
    check("guard: delivered-but-unconfirmed retry is impossible", lambda: h.write(
        "retry_payout", [state["a_pid1"]], account=a1, expect_error="never re-emitted"))
    check("state: pending unchanged after retry attempt", lambda: eq(
        (state_of(a)["pending"], h.read("get_payout", [state["a_pid1"]])["status"],
         h.read("get_payout_count")),
        (600, "pending", int(state["a_pid1"]) + 1)))
    check("error: non-recipient confirms payout", lambda: h.write(
        "confirm_payout", [state["a_pid1"]], account=a2,
        expect_error="only the payout recipient can confirm it"))
    check("write: recipient confirms delivery", lambda: h.write(
        "confirm_payout", [state["a_pid1"]], account=a1))
    check("state: confirmation settles the first payout", lambda: eq(
        (h.read("get_payout", [state["a_pid1"]])["status"], state_of(a)["pending"],
         state_of(a)["paid_out"]),
        ("delivered", 0, 600)))
    check("guard: confirmed payout cannot be retried", lambda: h.write(
        "retry_payout", [state["a_pid1"]], account=a1, expect_error="never re-emitted"))

    def claim_a2():
        eq(int(h.read("get_claimable_share", [a, str(a2.address)])), 400)
        h.write("claim_share", [a], account=a2)
        pid = str(int(h.read("get_payout_count")) - 1)
        state["a_pid2"] = pid
        eq(h.read("get_payout", [pid])["amount"], 400)
        h.write("confirm_payout", [pid], account=a2)
        row = state_of(a)
        eq(row["state"], "settled", "vault settled")
        eq((row["deposit"], row["allocated"], row["paid_out"], row["pending"], row["free"]),
           (1000, 1000, 1000, 0, 0), "full settlement")
        return "settled 600+400"
    check("write: last beneficiary settles vault A", claim_a2)

    check("accounting: ledger balanced after vault A settlement", lambda: eq(
        (h.read("get_accounting")["balanced"], state_of(a)["free"], state_of(a)["state"]),
        (True, 0, "settled")))
    # -- vault B: 101 units split 50/50, last beneficiary takes the dust -----

    def setup_b():
        vid, row = create(ob, 101, challenge=45)
        state["b"] = vid
        add(vid, ob, b1, "Bella Heir", 5000)
        add(vid, ob, b2, "Boris Heir", 5000)
        activate(vid, ob)
        return "vault=%s deposit=101" % vid
    check("write: create 101-unit 50/50 vault B", setup_b)

    b = state.get("b")

    def open_b():
        row = state_of(b)
        wait_until(int(row["last_heartbeat"]) + int(row["heartbeat_seconds"]), "vault B liveness window")
        h.write("open_claim", [b, OBITUARY], account=b1)
        row = state_of(b)
        eq(row["state"], "executable", "state")
        state["b_claims"] = int(row["claims_open_at"])
        return "claims_open_at=%s" % row["claims_open_at"]
    check("write: vault B death claim confirmed", open_b)

    def claim_b1():
        wait_until(state["b_claims"], "vault B challenge deadline")
        eq(int(h.read("get_claimable_share", [b, str(b1.address)])), 50)
        h.write("claim_share", [b], account=b1)
        pid = str(int(h.read("get_payout_count")) - 1)
        eq(h.read("get_payout", [pid])["amount"], 50)
        h.write("confirm_payout", [pid], account=b1)
        row = state_of(b)
        eq((row["allocated"], row["paid_out"], row["free"]), (50, 50, 51), "after first share")
        return "first share 50"
    check("write: first of 50/50 claims exactly 50", claim_b1)

    def claim_b2():
        eq(int(h.read("get_claimable_share", [b, str(b2.address)])), 51)
        h.write("claim_share", [b], account=b2)
        pid = str(int(h.read("get_payout_count")) - 1)
        payout = h.read("get_payout", [pid])
        eq(payout["amount"], 51, "dust lands on the last beneficiary")
        h.write("confirm_payout", [pid], account=b2)
        row = state_of(b)
        eq(row["state"], "settled", "settled")
        eq((row["deposit"], row["allocated"], row["paid_out"], row["free"]), (101, 101, 101, 0),
           "101 fully settled")
        return "last share 51 -> settled"
    check("write: last beneficiary receives the 1-unit dust", claim_b2)

    # -- vault C: 1000 units, upheld challenge pays a 50-unit bounty --------

    def setup_c():
        vid, row = create(oc, 1000, challenge=90)
        state["c"] = vid
        add(vid, oc, c1, "Cara Heir", 10000)
        activate(vid, oc)
        return "vault=%s deposit=1000" % vid
    check("write: create 1000-unit vault C", setup_c)

    c = state.get("c")

    def challenge_c():
        row = state_of(c)
        wait_until(int(row["last_heartbeat"]) + int(row["heartbeat_seconds"]), "vault C liveness window")
        h.write("open_claim", [c, OBITUARY], account=c1)
        row = state_of(c)
        eq(row["state"], "executable", "state")
        before = int(h.read("get_payout_count"))
        state["c_payouts_before"] = before
        state["c_claims"] = int(row["claims_open_at"])
        h.write("challenge_death", [c, ALIVE], value=MIN_CHALLENGE, account=x1)
        row = state_of(c)
        eq(row["state"], "active", "upheld challenge resets the vault")
        eq(row["challenge_verdict"], "upheld", "verdict")
        eq(str(row["challenger"]), str(x1.address), "challenger")
        eq((row["deposit"], row["allocated"], row["pending"], row["free"]), (1000, 50, 50, 950),
           "bounty reserved once")
        eq(int(h.read("get_payout_count")), before + 1, "one new payout")
        payout = h.read("get_payout", [str(before)])
        eq((payout["amount"], payout["vault_part"], payout["status"]), (100, 50, "pending"))
        eq(payout["reason"], "challenge:%s" % c)
        return "bounty=50 stake refunded in same payout"
    check("write: 1000-unit vault, upheld challenge, 50-unit bounty", challenge_c)

    check("error: challenger payout cannot be confirmed by stranger", lambda: h.write(
        "confirm_payout", [str(state["c_payouts_before"])], account=z1,
        expect_error="only the payout recipient can confirm it"))
    check("write: challenger confirms the combined payout", lambda: h.write(
        "confirm_payout", [str(state["c_payouts_before"])], account=x1))
    check("state: vault C keeps its 1000 deposit after the bounty", lambda: eq(
        (state_of(c)["deposit"], state_of(c)["allocated"], state_of(c)["pending"],
         state_of(c)["paid_out"]),
        (1000, 50, 0, 50)))
    check("error: second challenge without a new claim", lambda: h.write(
        "challenge_death", [c, ALIVE], value=MIN_CHALLENGE, account=x1,
        expect_error="vault has no executable claim"))

    def settle_c():
        row = state_of(c)
        wait_until(int(row["last_heartbeat"]) + int(row["heartbeat_seconds"]), "vault C liveness after challenge")
        h.write("open_claim", [c, OBITUARY], account=c1)
        row = state_of(c)
        eq(row["state"], "executable", "second claim executable")
        wait_until(int(row["claims_open_at"]), "vault C second deadline")
        h.write("veto_claim", [c], account=oc, expect_error="challenge window has already closed")
        h.write("claim_share", [c], account=c1)
        pid = str(int(h.read("get_payout_count")) - 1)
        eq(h.read("get_payout", [pid])["amount"], 950)
        h.write("confirm_payout", [pid], account=c1)
        row = state_of(c)
        eq(row["state"], "settled", "settled")
        eq((row["deposit"], row["allocated"], row["paid_out"], row["free"]), (1000, 1000, 1000, 0),
           "bounty plus share equal the deposit")
        return "bounty 50 + share 950 = 1000"
    check("write: vault C finishes with bounty plus remaining share", settle_c)

    # -- vault D: rejected challenge forfeits the stake exactly once --------

    def setup_d():
        vid, row = create(od, 500, challenge=90)
        state["d"] = vid
        add(vid, od, d1, "Dana Heir", 10000)
        activate(vid, od)
        return "vault=%s deposit=500" % vid
    check("write: create 500-unit vault D", setup_d)

    d = state.get("d")

    def reject_d():
        row = state_of(d)
        wait_until(int(row["last_heartbeat"]) + int(row["heartbeat_seconds"]), "vault D liveness window")
        h.write("open_claim", [d, OBITUARY], account=d1)
        row = state_of(d)
        eq(row["state"], "executable", "state")
        before = int(h.read("get_payout_count"))
        h.write("challenge_death", [d, EXAMPLE], value=MIN_CHALLENGE, account=z1)
        row = state_of(d)
        eq(row["challenge_verdict"], "rejected", "verdict")
        eq((row["deposit"], row["allocated"], row["pending"]), (550, 0, 0), "stake joins the deposit")
        eq(int(h.read("get_payout_count")), before, "no payout on a rejected challenge")
        state["d_claims"] = int(row["claims_open_at"])
        return "forfeited 50 -> deposit 550"
    check("write: fabricated liveness challenge is rejected", reject_d)

    def settle_d():
        row = state_of(d)
        eq(row["state"], "executable", "rejected challenge leaves the claim standing")
        wait_until(state["d_claims"], "vault D challenge deadline")
        h.write("claim_share", [d], account=d1)
        h.write("claim_share", [d], account=d1, expect_error="share already claimed")
        pid = str(int(h.read("get_payout_count")) - 1)
        payout = h.read("get_payout", [pid])
        eq(payout["amount"], 550, "forfeited stake is paid with the claim")
        h.write("confirm_payout", [pid], account=d1)
        row = state_of(d)
        eq(row["state"], "settled", "settled")
        eq((row["deposit"], row["allocated"], row["paid_out"], row["free"]),
           (550, 550, 550, 0), "forfeited stake paid exactly once")
        return "550 paid"
    check("write: forfeited stake is paid out exactly once", settle_d)

    # -- vault G: active cancel refunds the remaining deposit ---------------

    g = state.get("g")

    check("error: non-owner cancels active vault G", lambda: h.write(
        "cancel_vault", [g], account=z1, expect_error="only the vault owner can cancel"))
    check("write: owner cancels active vault G", lambda: h.write("cancel_vault", [g], account=og))
    check("state: cancel opens a single refund payout", lambda: eq(
        (state_of(g)["state"], state_of(g)["allocated"], state_of(g)["pending"]),
        ("cancelled", 100, 100)))
    check("guard: refund retry is impossible", lambda: h.write(
        "retry_payout", [str(int(h.read("get_payout_count")) - 1)], account=og,
        expect_error="never re-emitted"))
    check("write: owner confirms the refund", lambda: h.write(
        "confirm_payout", [str(int(h.read("get_payout_count")) - 1)], account=og))
    check("state: cancelled vault G is fully refunded", lambda: eq(
        (state_of(g)["paid_out"], state_of(g)["free"], state_of(g)["state"]),
        (100, 0, "cancelled")))

    # -- vault E: empty draft cancel ---------------------------------------

    def setup_e():
        vid, row = create(oe, 500, challenge=30)
        state["e"] = vid
        return "vault=%s" % vid
    check("write: create empty draft vault E", setup_e)

    e = state.get("e")

    check("error: empty vault cannot activate", lambda: h.write(
        "activate_vault", [e], account=oe, expect_error="add at least one beneficiary first"))
    check("error: non-owner cancels draft vault E", lambda: h.write(
        "cancel_vault", [e], account=z1, expect_error="only the vault owner can cancel"))
    check("write: owner cancels the empty draft", lambda: h.write("cancel_vault", [e], account=oe))
    check("write: owner confirms the draft refund", lambda: h.write(
        "confirm_payout", [str(int(h.read("get_payout_count")) - 1)], account=oe))
    check("state: empty draft refunded in full", lambda: eq(
        (state_of(e)["state"], state_of(e)["deposit"], state_of(e)["allocated"],
         state_of(e)["paid_out"], state_of(e)["free"]),
        ("cancelled", 500, 500, 500, 0)))
    check("error: cancelled vault cannot be cancelled again", lambda: h.write(
        "cancel_vault", [e], account=oe, expect_error="vault cannot be cancelled in its current state"))

    # -- vault H: disown returns the reserved share, never re-emits ---------

    def setup_h():
        vid, row = create(oh, 100, challenge=30)
        state["h"] = vid
        add(vid, oh, h1, "Hugo Heir", 10000)
        activate(vid, oh)
        return "vault=%s" % vid
    check("write: create 100-unit vault H", setup_h)

    hv = state.get("h")

    def heartbeat_h():
        row = state_of(hv)
        wait_until(int(row["last_heartbeat"]) + int(row["heartbeat_seconds"]), "vault H heartbeat")
        h.write("heartbeat", [hv], account=oh)
        row = state_of(hv)
        eq(row["state"], "active", "state")
        return "heartbeat accepted"
    check("write: owner heartbeat refreshes liveness", heartbeat_h)

    def disown_h():
        row = state_of(hv)
        wait_until(int(row["last_heartbeat"]) + int(row["heartbeat_seconds"]), "vault H liveness after heartbeat")
        h.write("open_claim", [hv, OBITUARY], account=h1)
        row = state_of(hv)
        eq(row["state"], "executable", "state")
        wait_until(int(row["claims_open_at"]), "vault H challenge deadline")
        h.write("claim_share", [hv], account=h1)
        pid = str(int(h.read("get_payout_count")) - 1)
        eq(h.read("get_payout", [pid])["status"], "pending")
        h.write("disown_payout", [pid], account=z1,
                expect_error="only the payout recipient can disown it")
        h.write("disown_payout", [pid], account=h1)
        payout = h.read("get_payout", [pid])
        eq((payout["status"], payout["amount"]), ("failed", 100))
        row = state_of(hv)
        eq((row["state"], row["allocated"], row["pending"], row["free"]),
           ("executable", 0, 0, 100), "reserved funds returned to the same vault")
        eq(h.read("get_beneficiary", [hv, str(h1.address)])["renounced"], True)
        h.write("confirm_payout", [pid], account=h1, expect_error="payout was disowned")
        h.write("claim_share", [hv], account=h1, expect_error="share was renounced")
        h.write("retry_payout", [pid], account=h1, expect_error="never re-emitted")
        h.write("cancel_vault", [hv], account=oh)
        h.write("confirm_payout", [str(int(h.read("get_payout_count")) - 1)], account=oh)
        row = state_of(hv)
        eq((row["state"], row["paid_out"], row["free"]), ("cancelled", 100, 0),
           "refunded and settled after the disown")
        return "failed transfer recovered at fund level only"
    check("write: disowned payout returns funds and blocks re-claim", disown_h)

    # -- vault I: deposit_more then active cancel ---------------------------

    def setup_i():
        vid, row = create(oi, 300, challenge=30)
        state["i"] = vid
        add(vid, oi, i1, "Ines Heir", 10000)
        activate(vid, oi)
        return "vault=%s" % vid
    check("write: create 300-unit vault I", setup_i)

    iv = state.get("i")

    check("error: non-owner deposits", lambda: h.write(
        "deposit_more", [iv], value=100, account=z1, expect_error="only the vault owner can deposit"))
    check("error: zero deposit", lambda: h.write(
        "deposit_more", [iv], value=0, account=oi, expect_error="send a positive deposit"))
    check("write: owner tops the vault up", lambda: h.write("deposit_more", [iv], value=200, account=oi))
    check("state: deposit_more grows the deposit", lambda: eq(
        (state_of(iv)["deposit"], state_of(iv)["free"]), (500, 500)))
    check("write: owner cancels the topped-up vault", lambda: h.write("cancel_vault", [iv], account=oi))
    check("write: owner confirms the topped-up refund", lambda: h.write(
        "confirm_payout", [str(int(h.read("get_payout_count")) - 1)], account=oi))
    check("state: topped-up vault is fully refunded", lambda: eq(
        (state_of(iv)["state"], state_of(iv)["allocated"], state_of(iv)["paid_out"],
         state_of(iv)["free"]),
        ("cancelled", 500, 500, 0)))
    check("error: deposit after settlement", lambda: h.write(
        "deposit_more", [iv], value=100, account=oi, expect_error="vault is not active"))

    # -- vault J: timing-sensitive guards on a long window -----------------

    def timing_guards_j():
        oj = create_account()
        j1 = create_account()
        vid, row = create(oj, 400, challenge=600)
        add(vid, oj, str(j1.address), "Juno Heir", 10000)
        activate(vid, oj)
        row = state_of(vid)
        wait_until(int(row["last_heartbeat"]) + int(row["heartbeat_seconds"]),
                   "vault J liveness window")
        h.write("open_claim", [vid, OBITUARY], account=j1)
        eq(state_of(vid)["state"], "executable", "claim executable")
        h.write("claim_share", [vid], account=j1,
                expect_error="challenge window is still open")
        h.write("challenge_death", [vid, ALIVE], value=MIN_CHALLENGE - 10, account=x1,
                expect_error="stake must equal min_challenge")
        h.write("veto_claim", [vid], account=oj)
        eq(state_of(vid)["state"], "active", "veto returns vault to active")
        h.write("cancel_vault", [vid], account=oj)
        h.write("confirm_payout", [str(int(h.read("get_payout_count")) - 1)], account=oj)
        row = state_of(vid)
        eq((row["state"], row["deposit"], row["allocated"], row["paid_out"], row["free"]),
           ("cancelled", 400, 400, 400, 0), "vault J fully settled")
        return "guards verified on a fresh 600s window"
    check("deadline: open-window guards hold on a long challenge window", timing_guards_j)
    # -- final conservation -------------------------------------------------

    def final_accounting():
        acc = h.read("get_accounting")
        eq(acc["balanced"], True, "balanced")
        eq(acc["received"], acc["allocated"] + acc["free"], "received == allocated + free")
        eq(acc["allocated"], acc["pending"] + acc["paid"], "allocated == pending + paid")
        eq(acc["pending"], 0, "no payout left pending")
        eq(acc["free"], 0, "no vault leaves free funds")
        return "received=%d allocated=%d paid=%d balanced=%s" % (
            acc["received"], acc["allocated"], acc["paid"], acc["balanced"])
    check("accounting: every GEN conserved across all vaults", final_accounting)

    elapsed = int(time.time() - START)
    print(flush=True)
    print("checks passed: %d" % len(PASSED))
    print("checks failed: %d" % len(FAILED))
    print("elapsed      : %ds" % elapsed)
    print("explorer     : https://explorer-studio.genlayer.com/address/" + address)
    if FAILED:
        for name, error in FAILED:
            print("FAIL  %s: %s" % (name, error))
        return 1
    print("HEIRLOOM_VAULT_SUITE: all %d checks passed" % len(PASSED))
    return 0


if __name__ == "__main__":
    sys.exit(main())
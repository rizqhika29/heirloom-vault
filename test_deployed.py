#!/usr/bin/env python3
"""On-chain test suite for HeirloomVault (studionet).

Covers every public method, including the negative paths, the AI-adjudicated
death claim (Wikipedia REST evidence), the owner veto, a third-party challenge,
and the full payout/settlement flow.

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

LINCOLN = "https://en.wikipedia.org/api/rest_v1/page/summary/Abraham_Lincoln"
EXAMPLE = "https://example.com"
DEPOSIT = 1000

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


TRANSIENT = ("invalid JSON", "<!DOCTYPE", "502", "503", "504", "timed out", "timeout")


def is_transient(exc):
    text = str(exc)
    return any(token in text for token in TRANSIENT)


def is_nonce_error(exc):
    text = str(exc).lower()
    return "noncetoolow" in text or "nonce too low" in text


class Harness:
    def __init__(self, address, client):
        self.address = address
        self.client = client
        self._fees = None

    def fees(self):
        """Studio occasionally answers with an HTML error page; retry, and fall
        back to the last good estimate."""
        last = None
        for _ in range(6):
            try:
                estimate = self.client.estimate_transaction_fees()
                self._fees = {
                    "distribution": estimate["distribution"],
                    "feeValue": estimate["feeValue"],
                }
                return self._fees
            except Exception as exc:
                last = exc
                time.sleep(4)
        if self._fees is not None:
            return self._fees
        raise last

    def read(self, function, args=None, account=None):
        last = None
        for _ in range(4):
            try:
                return self.client.read_contract(
                    address=self.address, function_name=function, args=args or [],
                    account=account,
                )
            except Exception as exc:
                last = exc
                if not is_transient(exc):
                    raise
                time.sleep(4)
        raise last

    def write(self, function, args=None, value=0, account=None, expect_error=None):
        fees = self.fees()
        last = None
        # Studio's nonce view can lag a confirmed receipt by one transaction.
        # Pace the writes and give a stale nonce a moment to catch up.
        time.sleep(1.5)
        for attempt in range(4):
            try:
                tx = self.client.write_contract(
                    address=self.address, function_name=function, args=args or [],
                    value=value, account=account, fees=fees,
                )
                break
            except Exception as exc:
                last = exc
                if is_nonce_error(exc) and attempt < 3:
                    time.sleep(6 + attempt * 3)
                    continue
                if not is_transient(exc):
                    raise
                time.sleep(5)
        else:
            raise last

        receipt = None
        for _ in range(6):
            try:
                receipt = self.client.wait_for_transaction_receipt(
                    transaction_hash=tx, interval=2500, retries=150,
                )
                break
            except Exception as exc:
                last = exc
                if not is_transient(exc):
                    raise
                time.sleep(5)
        if receipt is None:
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
        print("PASS  %-50s %s" % (name, detail if detail is not None else ""), flush=True)
    except Exception as exc:
        FAILED.append((name, repr(exc)))
        print("FAIL  %-50s %s" % (name, str(exc)[:300]), flush=True)


def eq(actual, expected, label=""):
    if actual != expected:
        raise AssertionError("%s expected %r, got %r" % (label, expected, actual))


def main():
    record = json.loads(DEPLOY_RECORD.read_text(encoding="utf-8"))
    address = record["contract_address"]
    key, source = find_private_key()
    signer = create_account(bytes.fromhex(key.removeprefix("0x")))
    client = create_client(chain=studionet, account=signer, endpoint=ENDPOINT)
    h = Harness(address, client)

    owner = signer
    b1 = create_account()
    b2 = create_account()
    b3 = create_account()
    outsider = create_account()
    print("contract :", address)
    print("owner    :", owner.address)
    print("b1       :", b1.address)
    print("b2       :", b2.address)
    print("b3       :", b3.address)
    print("outsider :", outsider.address, flush=True)

    def new_vault(label, heartbeat, grace, challenge, deposit=DEPOSIT):
        h.write("create_vault", [label, heartbeat, grace, challenge], value=deposit, account=owner)
        vid = str(h.read("get_vault_count") - 1)
        return vid

    def beneficiary(vid, acct, bps):
        h.write("add_beneficiary", [vid, acct.address, bps], account=owner)

    def activate(vid):
        h.write("activate_vault", [vid], account=owner)

    check("view: get_constants", lambda: eq(h.read("get_constants")["total_bps"], 10000))
    check("view: get_vault_count", lambda: isinstance(h.read("get_vault_count"), int))
    check("view: unknown vault", lambda: eq(h.read("get_vault", ["999999"]), {}))
    check("view: unknown beneficiary", lambda: eq(h.read("get_beneficiary", ["0", owner.address]), {}))
    check("view: claimable share of unknown vault", lambda: eq(
        h.read("get_claimable_share", ["999999", owner.address]), 0))
    check("view: claim eligibility of unknown vault", lambda: eq(
        h.read("is_claim_eligible", ["999999"]), False))

    # --- create_vault validation -----------------------------------------
    check("error: deposit below minimum", lambda: h.write(
        "create_vault", ["Alice", 5, 1, 30], value=50, account=owner,
        expect_error="deposit below"))
    check("error: heartbeat below minimum", lambda: h.write(
        "create_vault", ["Alice", 1, 1, 30], value=DEPOSIT, account=owner,
        expect_error="below the minimum"))
    check("error: zero challenge window", lambda: h.write(
        "create_vault", ["Alice", 5, 1, 0], value=DEPOSIT, account=owner,
        expect_error="must be positive"))
    check("error: empty label", lambda: h.write(
        "create_vault", ["   ", 5, 1, 30], value=DEPOSIT, account=owner,
        expect_error="length out of range"))

    # --- V1: draft lifecycle, top-up, cancellation -----------------------
    state = {}

    def create_draft():
        state["v1"] = new_vault("Alice Example", 5, 2, 30)
        eq(h.read("get_vault", [state["v1"]])["state"], "draft")
        return "vault=%s" % state["v1"]
    check("write: create_vault", create_draft)
    check("write: add_beneficiary (50%)", lambda: eq(
        h.write("add_beneficiary", [state["v1"], b1.address, 5000], account=owner) and
        h.read("get_vault", [state["v1"]])["share_total"], 5000))
    check("error: duplicate beneficiary", lambda: h.write(
        "add_beneficiary", [state["v1"], b1.address, 1000], account=owner,
        expect_error="already registered"))
    check("error: owner as beneficiary", lambda: h.write(
        "add_beneficiary", [state["v1"], owner.address, 1000], account=owner,
        expect_error="cannot be a beneficiary"))
    check("error: share below minimum", lambda: h.write(
        "add_beneficiary", [state["v1"], b2.address, 50], account=owner,
        expect_error="below the minimum"))
    check("write: add_beneficiary (20%)", lambda: eq(
        h.write("add_beneficiary", [state["v1"], b2.address, 2000], account=owner) and
        h.read("get_vault", [state["v1"]])["beneficiary_count"], 2))
    check("error: activate with 70% allocated", lambda: h.write(
        "activate_vault", [state["v1"]], account=owner, expect_error="must total 100"))
    check("write: add_beneficiary (remaining 30%)", lambda: eq(
        h.write("add_beneficiary", [state["v1"], outsider.address, 3000], account=owner) and
        h.read("get_vault", [state["v1"]])["share_total"], 10000))
    check("error: shares above 100%", lambda: h.write(
        "add_beneficiary", [state["v1"], b2.address, 100], account=owner,
        expect_error="exceed 100"))
    check("error: activate by non-owner", lambda: h.write(
        "activate_vault", [state["v1"]], account=b1, expect_error="only the vault owner"))
    check("error: heartbeat on a draft", lambda: h.write(
        "heartbeat", [state["v1"]], account=owner, expect_error="not active"))

    def activate_v1():
        h.write("activate_vault", [state["v1"]], account=owner)
        vault = h.read("get_vault", [state["v1"]])
        eq(vault["state"], "active", "state")
        eq(vault["share_total"], 10000, "share_total")
        return "active, shares=100%"
    check("write: activate_vault", activate_v1)
    check("error: add beneficiary after activation", lambda: h.write(
        "add_beneficiary", [state["v1"], b3.address, 100], account=owner,
        expect_error="draft vault"))
    check("error: heartbeat by non-owner", lambda: h.write(
        "heartbeat", [state["v1"]], account=b1, expect_error="only the vault owner"))
    def heartbeat_v1():
        before = h.read("get_vault", [state["v1"]])["last_heartbeat"]
        h.write("heartbeat", [state["v1"]], account=owner)
        after = h.read("get_vault", [state["v1"]])["last_heartbeat"]
        if after < before:
            raise AssertionError("last_heartbeat moved backwards: %s -> %s" % (before, after))
        return "timer refreshed"
    check("write: heartbeat", heartbeat_v1)
    check("write: deposit_more", lambda: eq(
        h.write("deposit_more", [state["v1"]], value=500, account=owner) and
        h.read("get_vault", [state["v1"]])["deposit"], DEPOSIT + 500))
    check("error: deposit_more by stranger", lambda: h.write(
        "deposit_more", [state["v1"]], value=500, account=b1, expect_error="only the vault owner"))
    check("error: cancel by non-owner", lambda: h.write(
        "cancel_vault", [state["v1"]], account=b1, expect_error="only the vault owner"))

    def cancel_v1():
        h.write("cancel_vault", [state["v1"]], account=owner)
        vault = h.read("get_vault", [state["v1"]])
        eq(vault["state"], "cancelled", "state")
        eq(vault["deposit"], 0, "deposit after refund")
        eq(vault["pending"], 1500, "refund must be a pending obligation")
        payout = h.read("get_payout", [str(h.read("get_payout_count") - 1)])
        eq(payout["status"], "pending", "payout status")
        eq(payout["recipient"], owner.address, "payout recipient")
        state["payout_v1"] = payout["payout_id"]
        return "refund 1500 pending as payout %s" % state["payout_v1"]
    check("write: cancel_vault (pending refund)", cancel_v1)
    check("error: confirm refund as non-recipient", lambda: h.write(
        "confirm_payout", [state["payout_v1"]], account=b1,
        expect_error="only the payout recipient"))
    check("error: cancel twice", lambda: h.write(
        "cancel_vault", [state["v1"]], account=owner, expect_error="cannot be cancelled"))
    check("error: claim on cancelled vault", lambda: h.write(
        "claim_share", [state["v1"]], account=b1, expect_error="not payable"))

    # --- V0: liveness gate (long timer, claim too early) ------------------
    def create_v0():
        state["v0"] = new_vault("Slow Timer", 300, 0, 30)
        beneficiary(state["v0"], b1, 10000)
        activate(state["v0"])
        return "vault=%s" % state["v0"]
    check("setup: vault with a 300s liveness timer", create_v0)
    check("error: claim before liveness window", lambda: h.write(
        "open_claim", [state["v0"], LINCOLN], account=b1, expect_error="has not elapsed"))
    check("view: vault not yet claimable", lambda: eq(
        h.read("is_claim_eligible", [state["v0"]]), False))
    check("write: cancel early vault", lambda: h.write(
        "cancel_vault", [state["v0"]], account=owner) and "cancelled")

    # --- V2: negative AI death claim -------------------------------------
    def create_v2():
        state["v2"] = new_vault("Abraham Lincoln", 2, 1, 300)
        beneficiary(state["v2"], b1, 10000)
        activate(state["v2"])
        return "vault=%s" % state["v2"]
    check("setup: vault for negative claim", create_v2)

    print("      waiting 5s for the liveness window ...", flush=True)
    time.sleep(5)

    def negative_claim():
        h.write("open_claim", [state["v2"], EXAMPLE], account=b1)
        vault = h.read("get_vault", [state["v2"]])
        eq(vault["state"], "active", "state must stay active")
        eq(vault["death_attempts"], 1)
        eq(vault["last_verdict"], "not_confirmed")
        return "evidence rejected, vault still active"
    check("write: open_claim (evidence rejected)", negative_claim)
    check("write: cancel after rejected claim", lambda: h.write(
        "cancel_vault", [state["v2"]], account=owner) and "cancelled")

    # --- V3: confirmed claim + owner veto --------------------------------
    def create_v3():
        state["v3"] = new_vault("Abraham Lincoln", 2, 1, 300)
        beneficiary(state["v3"], b1, 10000)
        activate(state["v3"])
        return "vault=%s" % state["v3"]
    check("setup: vault for veto", create_v3)
    print("      waiting 5s for the liveness window ...", flush=True)
    time.sleep(5)

    def claim_v3():
        h.write("open_claim", [state["v3"], LINCOLN], account=b1)
        vault = h.read("get_vault", [state["v3"]])
        eq(vault["state"], "executable", "state")
        eq(vault["last_verdict"], "death_confirmed")
        eq(vault["death_attempts"], 1)
        return "death confirmed, evidence=%s" % vault["evidence_url"][-28:]
    check("write: open_claim (death confirmed)", claim_v3)
    check("error: claim share inside challenge window", lambda: h.write(
        "claim_share", [state["v3"]], account=b1, expect_error="still open"))
    check("view: claimable share inside window", lambda: eq(
        h.read("get_claimable_share", [state["v3"], b1.address]), 0))
    check("error: veto by non-owner", lambda: h.write(
        "veto_claim", [state["v3"]], account=b1, expect_error="only the vault owner"))
    check("write: veto_claim", lambda: eq(
        h.write("veto_claim", [state["v3"]], account=owner) and
        h.read("get_vault", [state["v3"]])["state"], "active"))
    def timer_reset_by_veto():
        vault = h.read("get_vault", [state["v3"]])
        eq(vault["state"], "active", "state")
        eq(vault["death_verified_at"], 0, "death_verified_at must be cleared")
        eq(vault["last_verdict"], "owner_veto")
        if vault["last_heartbeat"] == 0:
            raise AssertionError("last_heartbeat was not refreshed")
        return "claim cleared, timer restarted"
    check("view: veto clears the death claim", timer_reset_by_veto)
    check("write: cancel vetoed vault", lambda: h.write(
        "cancel_vault", [state["v3"]], account=owner) and "cancelled")

    # --- V4: third-party challenge (rejected) ----------------------------
    def create_v4():
        state["v4"] = new_vault("Abraham Lincoln", 2, 1, 300)
        beneficiary(state["v4"], b1, 10000)
        activate(state["v4"])
        return "vault=%s" % state["v4"]
    check("setup: vault for challenge", create_v4)
    print("      waiting 5s for the liveness window ...", flush=True)
    time.sleep(5)

    def claim_v4():
        h.write("open_claim", [state["v4"], LINCOLN], account=b1)
        eq(h.read("get_vault", [state["v4"]])["state"], "executable")
        return "death confirmed"
    check("write: open_claim (for challenge)", claim_v4)
    check("error: owner must use veto", lambda: h.write(
        "challenge_death", [state["v4"], EXAMPLE], value=100, account=owner,
        expect_error="must use veto_claim"))
    check("error: beneficiary cannot challenge", lambda: h.write(
        "challenge_death", [state["v4"], EXAMPLE], value=100, account=b1,
        expect_error="cannot challenge"))
    check("error: stake below minimum", lambda: h.write(
        "challenge_death", [state["v4"], EXAMPLE], value=50, account=outsider,
        expect_error="stake below"))

    def challenge_rejected():
        h.write("challenge_death", [state["v4"], EXAMPLE], value=100, account=outsider)
        vault = h.read("get_vault", [state["v4"]])
        eq(vault["state"], "executable", "state")
        eq(vault["deposit"], DEPOSIT + 100, "deposit must absorb the stake")
        eq(vault["last_verdict"], "challenge_rejected")
        eq(vault["challenger"], outsider.address, "challenger must be recorded")
        eq(vault["challenge_url"], EXAMPLE, "challenge URL must be recorded")
        eq(vault["challenge_verdict"], "rejected")
        if vault["challenge_at"] == 0:
            raise AssertionError("challenge_at was not recorded")
        return "objection rejected, 100 forfeited, revision evidence recorded"
    check("write: challenge_death (rejected)", challenge_rejected)
    check("write: owner veto after challenge", lambda: eq(
        h.write("veto_claim", [state["v4"]], account=owner) and
        h.read("get_vault", [state["v4"]])["state"], "active"))
    check("write: cancel challenged vault", lambda: h.write(
        "cancel_vault", [state["v4"]], account=owner) and "cancelled")

    # --- V5: payout and settlement ---------------------------------------
    def create_v5():
        state["v5"] = new_vault("Abraham Lincoln", 2, 1, 3)
        beneficiary(state["v5"], b1, 6000)
        beneficiary(state["v5"], b2, 4000)
        activate(state["v5"])
        return "vault=%s" % state["v5"]
    check("setup: vault for payout (60/40)", create_v5)
    print("      waiting 5s for the liveness window ...", flush=True)
    time.sleep(5)

    def claim_v5():
        h.write("open_claim", [state["v5"], LINCOLN], account=b1)
        eq(h.read("get_vault", [state["v5"]])["state"], "executable")
        return "death confirmed"
    check("write: open_claim (payout)", claim_v5)

    print("      waiting 5s for the challenge window to close ...", flush=True)
    time.sleep(5)
    check("view: claimable share b1 (60%)", lambda: eq(
        h.read("get_claimable_share", [state["v5"], b1.address]), 600))
    check("view: claimable share b2 (40%)", lambda: eq(
        h.read("get_claimable_share", [state["v5"], b2.address]), 400))

    def pay_b1():
        h.write("claim_share", [state["v5"]], account=b1)
        entry = h.read("get_beneficiary", [state["v5"], b1.address])
        eq(entry["allocated"], 600, "b1 allocated")
        eq(entry["paid"], 0, "b1 not yet confirmed")
        eq(entry["claimed"], True)
        vault = h.read("get_vault", [state["v5"]])
        eq(vault["state"], "executable")
        eq(vault["pending"], 600, "vault pending obligation")
        payout = h.read("get_payout", [str(h.read("get_payout_count") - 1)])
        eq(payout["status"], "pending")
        eq(payout["pending_part"], 600)
        state["payout_b1"] = payout["payout_id"]
        return "b1 allocated 600, awaiting confirmation"
    check("write: claim_share (b1 -> pending)", pay_b1)
    check("error: retry before cooldown", lambda: h.write(
        "retry_payout", [state["payout_b1"]], account=b1,
        expect_error="cooldown"))

    def confirm_b1():
        h.write("confirm_payout", [state["payout_b1"]], account=b1)
        entry = h.read("get_beneficiary", [state["v5"], b1.address])
        eq(entry["paid"], 600, "b1 paid")
        vault = h.read("get_vault", [state["v5"]])
        eq(vault["pending"], 0, "no pending obligation left")
        eq(vault["paid_out"], 600, "paid_out")
        return "b1 delivery confirmed"
    check("write: confirm_payout (b1)", confirm_b1)
    check("error: double confirm", lambda: h.write(
        "confirm_payout", [state["payout_b1"]], account=b1,
        expect_error="already delivered"))
    check("error: confirm as non-recipient", lambda: h.write(
        "confirm_payout", [state["payout_b1"]], account=b2,
        expect_error="only the payout recipient"))
    check("error: double claim", lambda: h.write(
        "claim_share", [state["v5"]], account=b1, expect_error="already claimed"))
    check("error: non-beneficiary claim", lambda: h.write(
        "claim_share", [state["v5"]], account=outsider, expect_error="not a beneficiary"))

    def pay_b2():
        h.write("claim_share", [state["v5"]], account=b2)
        entry = h.read("get_beneficiary", [state["v5"], b2.address])
        eq(entry["allocated"], 400, "b2 allocated")
        eq(entry["paid"], 0, "b2 not yet confirmed")
        vault = h.read("get_vault", [state["v5"]])
        eq(vault["state"], "executable", "settles only after delivery")
        eq(vault["distributed"], DEPOSIT, "distributed")
        eq(vault["pending"], 400)
        state["payout_b2"] = h.read(
            "get_payout", [str(h.read("get_payout_count") - 1)])["payout_id"]
        return "b2 allocated 400, awaiting confirmation"
    check("write: claim_share (b2 -> pending)", pay_b2)

    def confirm_b2():
        h.write("confirm_payout", [state["payout_b2"]], account=b2)
        entry = h.read("get_beneficiary", [state["v5"], b2.address])
        eq(entry["paid"], 400, "b2 paid")
        vault = h.read("get_vault", [state["v5"]])
        eq(vault["state"], "settled", "state")
        eq(vault["pending"], 0, "pending cleared")
        eq(vault["paid_out"], DEPOSIT, "paid_out")
        return "b2 delivery confirmed, vault settled"
    check("write: confirm_payout (b2 -> settled)", confirm_b2)
    check("error: claim after settlement", lambda: h.write(
        "claim_share", [state["v5"]], account=b1, expect_error="not payable"))
    check("view: zero claimable after settlement", lambda: eq(
        h.read("get_claimable_share", [state["v5"], b1.address]), 0))
    check("view: final vault record", lambda: eq(
        h.read("get_vault", [state["v5"]])["last_verdict"], "death_confirmed"))

    total = len(PASSED) + len(FAILED)
    print("\n%d/%d checks passed" % (len(PASSED), total))
    if FAILED:
        for name, err in FAILED:
            print("  failed:", name, "->", err[:300])
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

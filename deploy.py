#!/usr/bin/env python3
"""Deploy HeirloomVault to GenLayer Studio (studionet).

Usage:
    python deploy.py

Wallet resolution order:
    1. GENLAYER_PRIVATE_KEY environment variable
    2. ./.deploy_key            (key or address-only record)
    3. ../*/.deploy_key         (reuse a wallet that already lives in the repo)
    4. E:/Contract Gen Layer/work-reward-consensus/.deploy_key

Constructor args (min_deposit, min_heartbeat_seconds, min_challenge) can be
overridden with MIN_DEPOSIT / MIN_HEARTBEAT_SECONDS / MIN_CHALLENGE.
"""
import json
import os
import sys
from pathlib import Path

from genlayer_py import create_account, create_client
from genlayer_py.chains import studionet

ROOT = Path(__file__).resolve().parent
CONTRACT_FILE = ROOT / "contracts" / "heirloom_vault.py"
KEY_FILE = ROOT / ".deploy_key"
ENDPOINT = os.environ.get("GENLAYER_ENDPOINT", "https://studio.genlayer.com/api")

MIN_DEPOSIT = int(os.environ.get("MIN_DEPOSIT", "100"))
MIN_HEARTBEAT = int(os.environ.get("MIN_HEARTBEAT_SECONDS", "2"))
MIN_CHALLENGE = int(os.environ.get("MIN_CHALLENGE", "100"))
CONSTRUCTOR_ARGS = [MIN_DEPOSIT, MIN_HEARTBEAT, MIN_CHALLENGE]


def find_private_key():
    raw = os.environ.get("GENLAYER_PRIVATE_KEY", "").strip()
    if raw:
        return raw, "GENLAYER_PRIVATE_KEY"

    candidates = [KEY_FILE]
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
    raise SystemExit("no wallet key found: set GENLAYER_PRIVATE_KEY or add a .deploy_key")


def fee_override(client):
    estimate = client.estimate_transaction_fees()
    return {"distribution": estimate["distribution"], "feeValue": estimate["feeValue"]}


def execution_error(receipt):
    consensus = receipt.get("consensus_data") or {}
    leader = consensus.get("leader_receipt") or []
    if isinstance(leader, list):
        leader = leader[0] if leader else {}
    if not isinstance(leader, dict):
        return ""
    for key in ("error", "stderr"):
        if leader.get(key):
            return str(leader[key])[:400]
    payload = (leader.get("result") or {}).get("payload")
    if payload is not None:
        return str(payload)[:400]
    return ""


def main():
    code = CONTRACT_FILE.read_text(encoding="utf-8")
    key, source = find_private_key()
    account = create_account(bytes.fromhex(key.removeprefix("0x")))
    client = create_client(chain=studionet, account=account, endpoint=ENDPOINT)

    print("deployer :", account.address)
    print("key from :", source)
    print("endpoint :", ENDPOINT)
    print("args     :", CONSTRUCTOR_ARGS)

    tx_hash = client.deploy_contract(
        code=code, args=CONSTRUCTOR_ARGS, fees=fee_override(client)
    )
    print("tx       :", tx_hash)

    receipt = client.wait_for_transaction_receipt(
        transaction_hash=tx_hash, interval=3000, retries=120
    )
    outcome = receipt.get("txExecutionResultName") or receipt.get("result_name")
    print("outcome  :", outcome)
    if outcome != "FINISHED_WITH_RETURN":
        print("error    :", execution_error(receipt))
        raise SystemExit("deployment failed")

    address = receipt.get("recipient") or receipt.get("to_address")
    print("address  :", address)
    print("explorer : https://explorer-studio.genlayer.com/address/" + str(address))

    record = {
        "address": account.address,
        "contract_address": address,
        "network": "studionet",
        "endpoint": ENDPOINT,
        "tx_hash": tx_hash,
        "constructor_args": CONSTRUCTOR_ARGS,
        "wallet_source": source,
    }
    KEY_FILE.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print("saved    :", KEY_FILE)
    return 0


if __name__ == "__main__":
    sys.exit(main())

# HeirloomVault

**A dead-man's switch for self-custody inheritance, with a contestable death
claim and a payout that can never be paid twice.**

The owner funds a vault, names beneficiaries whose shares must add up to 100%,
and keeps pinging `heartbeat()`. If the heartbeat stops, a beneficiary can open a
death claim with a public evidence URL. GenLayer validators fetch that page and
agree on whether it reports the owner's death. A confirmed claim is still not
final: the owner can veto it with a heartbeat, and any unrelated party can stake
a liveness objection against it. Only after that challenge window closes can
beneficiaries claim their exact share, and the transfer is emitted by the
recipient's own confirmation call - once, atomically.

| | |
|---|---|
| Network | GenLayer Studio (studionet) |
| Contract (v2) | `0x77A5809D59569106a1Ddb5895c840fff1f7D57Dd` |
| Explorer | https://explorer-studio.genlayer.com/address/0x77A5809D59569106a1Ddb5895c840fff1f7D57Dd |
| Deploy tx | `0x0ba81cc0bdc3949ddd6973c47a590fd8054430723e8c492f4b7da881479a1385` |
| Deployer | `0xEb97bf78b17BC9bdE4cEc955f27F95B14E221B6d` |
| Constructor | `min_deposit = 100`, `min_heartbeat_seconds = 20`, `min_challenge = 50` |
| On-chain suite | 82/82 checks passed, 3151 s |
| Source | `contracts/heirloom_vault.py` |

v1 (archived, superseded) lived at
`0xAEb274166141fe4276330566Dc1a9140dfE30de2`.

---

## Steward review: what v2 fixes

1. **No re-emission, and no transfer without the recipient.** v1 created a
   payout by emitting the transfer and letting the recipient `confirm_payout`
   later; `retry_payout` re-emitted when confirmation was missing, so a
   recipient who *had* received the funds could be paid a second time by simply
   staying quiet. v2 moves the emission into `confirm_payout`: claiming reserves
   the slice (`allocated`, `pending`) and emits nothing, and the recipient's
   confirmation emits the transfer **and** marks it delivered in one atomic
   write. If the emission fails the call reverts, the payout stays pending and
   the recipient can retry; a delivered payout is never emitted again.

2. **A disowned payout returns only its own vault's money.** Because nothing is
   emitted before confirmation, `disown_payout` is an honest statement ("I did
   not receive it") rather than an unverifiable claim: the reserved slice goes
   back to the same vault, and a later `cancel_vault` refund is funded by that
   vault, not by another vault's deposit. `retry_payout` still exists but always
   reverts with the policy text, so old callers fail closed.

3. **Challenge bounties are charged exactly once.** v1 both reduced `deposit`
   and increased `distributed` by the bounty. v2 only allocates it
   (`allocated += bounty`), leaves `deposit` untouched (the challenger's returned
   stake is not vault money), and counts only the bounty as vault-sourced value
   when the challenger confirms. A rejected challenge adds its stake to the
   vault exactly once. On a 1000-unit vault the 50-unit bounty moves
   `allocated` from 0 to 50 and pays the challenger 50 (stake refunded in the
   same payout).

4. **Rounding dust goes to the final beneficiary.** The last unclaimed
   beneficiary receives the free balance (`deposit - allocated`), so 101 units
   split 50/50 settle as 50 + 51 instead of stranding 1 unit. A renounced share
   is not reopened; its funds flow into that same final distribution.

5. **Payout and veto/challenge windows are mutually exclusive at the deadline.**
   `veto_claim` and `challenge_death` require `now <= claims_open_at`;
   `claim_share` requires `now > claims_open_at`. There is no timestamp at which
   both branches are legal.

---

## Lifecycle

```
owner                      beneficiary                 validators
  |                             |                          |
  |-- create_vault(deposit)     |                          |
  |-- add_beneficiary(...)      |                          |
  |-- activate_vault()          |                          |
  |                             |                          |
  |-- heartbeat() ...           |                          |
  |      (stops)                |                          |
  |                             |-- open_claim(url) ------>|  fetch evidence
  |                             |                          |  LLM: died?
  |                             |<-- active | executable ---|
  |                             |                          |
  |-- veto_claim()  (still alive, cancels the claim)        |
  |        or                   |                          |
  |                       outsider -- challenge_death(url, stake) --> alive?
  |                             |                          |
  |       (challenge window closes)                         |
  |                             |-- claim_share() --> pending (reserved only)
  |                             |-- confirm_payout() --> emitted + delivered
  |                             |   or disown_payout() -> funds back to vault
```

### States

| state | meaning |
|---|---|
| `draft` | funded, beneficiaries still being configured |
| `active` | armed; heartbeat keeps it alive |
| `executable` | a death claim was confirmed; challenge window open, then payable |
| `settled` | every share has been allocated and its delivery confirmed |
| `cancelled` | owner withdrew the unclaimed balance (a pending refund obligation) |

### Claim rules

1. **Time gate.** `open_claim` is only possible after
   `last_heartbeat + heartbeat_seconds + grace_seconds`.
2. **Evidence gate.** The page is fetched, stripped of HTML and truncated to
   6 kB. The model must answer a single boolean (`confirmed`) plus a verbatim
   quote, and the contract re-checks that the quote occurs in the same freshly
   fetched text. A `true` without a supported quote is treated as not confirmed.
3. **Consensus gate.** Every validator re-fetches the same URL, re-runs the same
   prompt and must agree on the boolean (and stay within 25 confidence points).
   Disagreement reverts the transaction instead of paying out.
4. **Challenge gate.** After confirmation the vault is `executable` but not
   payable. The owner may `veto_claim` (proves the key is alive), and any
   non-beneficiary may `challenge_death` with a staked liveness URL, both only
   while `now <= claims_open_at`.
5. **Payout gate.** `claim_share` is rejected until
   `death_verified_at + challenge_seconds` has passed.

---

## Economics

* **Challenger stake.** `challenge_death` requires at least `min_challenge`.
  If the liveness objection is upheld, the challenger gets the stake back plus a
  bounty of 5% of the vault deposit (capped by the free balance), and the vault
  returns to `active` with a fresh timer. If the objection fails, the stake is
  added to the vault and shared by the beneficiaries.
* **Veto is free.** The owner does not need a stake to cancel a false claim -
  the signature is the proof.
* **Shares.** Basis points validated to total exactly 10_000 before activation,
  with a 1% minimum per beneficiary and at most 16 beneficiaries.
* **Dust.** The final unclaimed beneficiary receives `deposit - allocated`,
  so integer division never strands value.

---

## API

### Writes

| method | caller | value | description |
|---|---|---|---|
| `create_vault(owner_label, heartbeat_seconds, grace_seconds, challenge_seconds)` | anyone | deposit | creates a draft vault |
| `add_beneficiary(vault_id, account, label, share_bps)` | owner | - | adds a beneficiary while in draft |
| `activate_vault(vault_id)` | owner | - | arms the switch (shares must total 100%) |
| `heartbeat(vault_id)` | owner | - | resets the liveness timer |
| `deposit_more(vault_id)` | owner | > 0 | tops up an active vault |
| `open_claim(vault_id, evidence_url)` | beneficiary | - | AI-adjudicated death claim |
| `veto_claim(vault_id)` | owner | - | cancels a confirmed claim inside the window |
| `challenge_death(vault_id, evidence_url)` | unrelated party | stake | staked liveness objection |
| `claim_share(vault_id)` | beneficiary | - | reserves the exact share as a pending payout (no transfer yet) |
| `confirm_payout(payout_id)` | payout recipient | - | emits the reserved transfer and marks it delivered, atomically |
| `disown_payout(payout_id)` | payout recipient | - | renounces an unreceived pending payout; funds return to its vault |
| `retry_payout(payout_id)` | payout recipient | - | always reverts: a payout is never re-emitted |
| `cancel_vault(vault_id)` | owner | - | refunds the unclaimed balance as a pending payout |

### Views

| method | returns |
|---|---|
| `get_constants()` | tunables |
| `get_accounting()` | `received`, `allocated`, `pending`, `paid`, `free`, `balanced` |
| `get_vault_count()` | number of vaults |
| `get_vault(vault_id)` | state, timers, deposit, allocated, pending, paid_out, free, verdict, last challenge |
| `get_beneficiary(vault_id, account)` | share, claimed flag, paid amount, renounced flag |
| `get_payout(payout_id)` | recipient, amount, reason, status, timestamps |
| `get_payout_count()` | number of obligations ever created |
| `get_claimable_share(vault_id, account)` | what the beneficiary could claim now |
| `is_claim_eligible(vault_id)` | has the liveness window elapsed? |

---

## Security model

* **Shares cannot drift.** `share_total` is checked before activation and never
  edited afterwards; payouts are computed from the stored `share_bps`.
* **Bounded transfers.** Every payout is bounded by the vault's free balance, so
  rounding or a hostile deposit path cannot overdraw the vault.
* **Atomic, single-emission payouts.** A claim, refund or upheld challenge only
  reserves money; `confirm_payout` emits and settles in one write. A failed
  emission reverts the whole call, so a payout stays pending and retryable
  without ever paying twice. `pending` and `paid_out` keep the state visible.
* **Per-vault accounting.** A disowned payout returns only its own vault's
  slice; no vault can spend another vault's deposit.
* **Challenge evidence is preserved.** `challenge_death` stores the challenger,
  the exact URL it judged, the verdict and the timestamp.
* **Role separation.** Only the owner configures, arms, heartbeats, vetoes and
  cancels. Only registered beneficiaries claim. Beneficiaries cannot challenge
  their own claim, and the owner cannot stake a challenge (they have the veto).
* **Evidence binding.** `open_claim` stores the URL that was actually judged;
  `challenge_death` judges only the challenger's URL and records it.
* **AI + consensus.** The model proposes; the contract validates the payload
  shape and the quote, and validators re-run the whole pipeline. A failed
  consensus reverts the transaction and leaves the vault untouched.
* **Deadline exclusivity.** Veto/challenge end exactly when claims begin.

### Known limits

* The contract trusts the evidence page. A determined heir can submit a
  misleading page; the challenge round, the owner veto and the quote check are
  the counterweights, not a proof of death.
* A successful third-party challenge needs an AI verdict of "alive" against a
  previously confirmed death. The on-chain suite exercises the rejected branch
  (stake forfeited) end to end; the upheld branch is implemented as well.
* After a disowned share the vault stays `executable` with free funds; there is
  no permissionless escape, so the owner must call `cancel_vault` (and confirm
  the refund) to recover those funds.
* Timers are second-granularity wall clock. The deployed instance uses 20-second
  heartbeats so the whole flow is testable on Studio; production values would be
  days or weeks.
* Amounts are wei-scale on Studio; a production deployment would fund the vault
  with real GEN.

---

## Deploy and test

```bash
pip install -r requirements.txt

# uses GENLAYER_PRIVATE_KEY, or reuses ../*/.deploy_key from this repo
python deploy.py

# full on-chain suite: AI death claims, veto, challenge, payouts, error paths
python test_deployed.py
```

Environment overrides: `GENLAYER_ENDPOINT`, `GENLAYER_PRIVATE_KEY`,
`MIN_DEPOSIT`, `MIN_HEARTBEAT_SECONDS`, `MIN_CHALLENGE`.

### On-chain test evidence

`python test_deployed.py` against `0x77A5809D...57Dd`:

```
checks passed: 82
checks failed: 0
elapsed      : 3151s
```

The suite covers: constructor validation (deposit, heartbeat and challenge
minimums), the draft lifecycle (share validation, duplicate and owner
beneficiaries, over-allocation, activation gate), heartbeats and role checks,
top-ups, the liveness gate, a rejected and a confirmed death claim, the
challenge-window block on claims, owner veto and timer reset, the challenge
window guards, a third-party challenge whose liveness evidence wins (bounty
charged once, stake refunded in the same payout, vault deposit unchanged), a
fabricated liveness challenge that loses its stake (stake added to the vault),
claim reservations, delivered-but-unconfirmed retry rejection, atomic delivery
confirmation, double-claim / double-confirm / non-recipient rejection, disown
with per-vault refund and re-claim rejection, the 1000-unit vault paying a
50-unit bounty, the 101-unit 50/50 split paying 50 + 51, topping up and
refunding, cancel-with-refund, deadline exclusivity on a fresh 600-second
window, and final accounting (`received == allocated`, `paid <= received`).

Evidence pages used:

* `https://raw.githubusercontent.com/rizqhika29/heirloom-vault/main/fixtures/obituary.html`
  - a local obituary fixture for `John Smith`, so the verdict is deterministic
  and does not depend on Wikipedia changing.
* `https://raw.githubusercontent.com/rizqhika29/heirloom-vault/main/fixtures/alive.html`
  - the same name in a birthday announcement, used for liveness objections.
# HeirloomVault

**A dead-man's switch for self-custody inheritance, with a contestable death
claim.**

The owner funds a vault, names beneficiaries whose shares must add up to 100%,
and keeps pinging `heartbeat()`. If the heartbeat stops, a beneficiary can open a
death claim with a public evidence URL. GenLayer validators fetch that page and
agree on whether it reports the owner's death. A confirmed claim is still not
final: the owner can veto it with a heartbeat, and any unrelated party can stake
a liveness objection against it. Only after that challenge window closes can
beneficiaries withdraw their exact share.

| | |
|---|---|
| Network | GenLayer Studio (studionet) |
| Contract | `0xAEb274166141fe4276330566Dc1a9140dfE30de2` |
| Explorer | https://explorer-studio.genlayer.com/address/0xAEb274166141fe4276330566Dc1a9140dfE30de2 |
| Deploy tx | `0xb2d9a7252f78a35673859ac85661559c72771bb530aa6fc101a394536e24f401` |
| Deployer | `0xEb97bf78b17BC9bdE4cEc955f27F95B14E221B6d` |
| Constructor | `min_deposit = 100`, `min_heartbeat_seconds = 2`, `min_challenge = 100` |
| Source | `contracts/heirloom_vault.py` |

---

## Why this contract exists

Self-custody has an inheritance hole. Hand a lawyer the seed phrase and you have
given away the keys today. Tell nobody and the estate is destroyed by
attrition. The usual "dead man's switch" answer is worse than it looks: the
first person to notice a missed heartbeat can trigger it, and the contract has
no concept of *why* the heartbeat stopped - a lost laptop, a holiday, a jail
sentence and a death all look the same.

HeirloomVault separates **liveness** from **death** and makes the second one
contestable:

* a missed heartbeat only makes the vault *claimable*, never distributed;
* a claim needs public evidence that validators independently read;
* the owner can still veto a false claim with a single heartbeat;
* a stranger can stake a liveness objection and be paid for being right;
* money moves only after the challenge window, in exact basis-point shares.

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
  |                             |-- claim_share() --> pending payout
  |                             |-- confirm_payout() --> settled
```

### States

| state | meaning |
|---|---|
| `draft` | funded, beneficiaries still being configured |
| `active` | armed; heartbeat keeps it alive |
| `executable` | a death claim was confirmed; challenge window open |
| `settled` | every share has been allocated and its delivery confirmed |
| `cancelled` | owner withdrew the unclaimed balance (a pending refund obligation) |

### Claim rules

1. **Time gate.** `open_claim` is only possible after
   `last_heartbeat + heartbeat_seconds + grace_seconds`.
2. **Evidence gate.** The page is fetched, stripped of HTML and truncated to
   6 kB. The model must answer a single boolean (`confirmed`) plus a verbatim
   quote. A `true` without a quote that actually appears on the page is
   downgraded to `false` - the model cannot manufacture a death.
3. **Consensus gate.** Every validator re-fetches the same URL, re-runs the same
   prompt and must agree on the boolean (and stay within 25 confidence points).
   Disagreement reverts the transaction instead of paying out.
4. **Challenge gate.** After confirmation the vault is `executable` but not
   payable. The owner may `veto_claim` (proves the key is alive), and any
   non-beneficiary may `challenge_death` with a staked liveness URL.
5. **Payout gate.** `claim_share` is rejected until
   `death_verified_at + challenge_seconds` has passed.

---

## Economics

* **Challenger stake.** `challenge_death` requires at least `min_challenge`.
  If the liveness objection is upheld, the challenger gets the stake back plus a
  bounty of 5% of the vault deposit (capped by the undistributed balance), and
  the vault returns to `active` with a fresh timer. If the objection fails,
  the stake is added to the vault and shared by the beneficiaries.
* **Veto is free.** The owner does not need a stake to cancel a false claim -
  the signature is the proof. This is deliberate: an actually-dead owner cannot
  veto, and an actually-alive owner should not have to pay to prove it.
* **Shares.** Basis points validated to total exactly 10_000 before activation,
  with a 1% minimum per beneficiary and at most 16 beneficiaries.

---

## API

### Writes

| method | caller | value | description |
|---|---|---|---|
| `create_vault(owner_label, heartbeat_seconds, grace_seconds, challenge_seconds)` | anyone | deposit | creates a draft vault |
| `add_beneficiary(vault_id, account, share_bps)` | owner | - | adds a beneficiary while in draft |
| `activate_vault(vault_id)` | owner | - | arms the switch (shares must total 100%) |
| `heartbeat(vault_id)` | owner | - | resets the liveness timer |
| `deposit_more(vault_id)` | owner | > 0 | tops up an active vault |
| `open_claim(vault_id, evidence_url)` | beneficiary | - | AI-adjudicated death claim |
| `veto_claim(vault_id)` | owner | - | cancels a confirmed claim inside the window |
| `challenge_death(vault_id, evidence_url)` | unrelated party | stake | staked liveness objection |
| `claim_share(vault_id)` | beneficiary | - | allocates the exact share and emits a pending payout |
| `confirm_payout(payout_id)` | payout recipient | - | acknowledges delivery; settles the obligation (and the vault, if it was the last one) |
| `retry_payout(payout_id)` | payout recipient | - | re-emits a bounced transfer after the 30s cooldown (max 3 attempts) |
| `cancel_vault(vault_id)` | owner | - | refunds the unclaimed balance as a pending payout |

### Views

| method | returns |
|---|---|
| `get_constants()` | tunables |
| `get_vault_count()` | number of vaults |
| `get_vault(vault_id)` | full record: state, timers, deposit, distributed, pending, paid_out, verdict, last challenge (who, URL, verdict, time) |
| `get_beneficiary(vault_id, account)` | share, claimed flag, allocated amount, confirmed paid amount |
| `get_payout(payout_id)` | recipient, amount, reason, status, attempts, timestamps |
| `get_payout_count()` | number of obligations ever created |
| `get_claimable_share(vault_id, account)` | what the beneficiary could claim now |
| `is_claim_eligible(vault_id)` | has the liveness window elapsed? |

---

## Security model

* **Shares cannot drift.** `share_total` is checked before activation and never
  edited afterwards; payouts are computed from the stored `share_bps`.
* **Bounded transfers.** Every payout is bounded by `deposit - distributed`,
  so rounding or a hostile deposit path cannot overdraw the vault; the last
  claim absorbs any integer-division dust.
* **Two-phase payouts.** A claim, refund or upheld challenge never marks money
  as delivered. It creates a `Payout` obligation and emits the transfer; the
  recipient confirms delivery (`confirm_payout`), or re-emits after the 30s
  cooldown (`retry_payout`, max 3 attempts). The vault records `pending` and
  `paid_out`, so a bounced transfer stays visible instead of vanishing.
* **Challenge evidence is preserved.** `challenge_death` stores the challenger,
  the exact URL it judged, the verdict and the timestamp, so the evidence behind
  each revision of the claim survives even if the claim is later vetoed.
* **Role separation.** Only the owner configures, arms, heartbeats, vetoes and
  cancels. Only registered beneficiaries claim. Beneficiaries are explicitly
  forbidden from challenging their own claim, and the owner is explicitly
  forbidden from staking a challenge (they have the veto).
* **Evidence binding.** `open_claim` stores the URL that was actually judged;
  `challenge_death` judges only the challenger's URL and records it.
* **AI + consensus.** The model proposes; the contract validates the payload
  shape (`_verdict_ok`) and the validators re-run the whole pipeline. A failed
  consensus reverts the transaction and leaves the vault untouched.
* **Veto window.** `veto_claim` and `challenge_death` are both rejected after
  `death_verified_at + challenge_seconds`, so a payout cannot be reversed after
  beneficiaries have been paid.

### Known limits

* The contract trusts the evidence page. A determined heir can submit a
  misleading page; the challenge round, the owner veto and the quote check are
  the counterweights, not a proof of death.
* A successful third-party challenge needs an AI verdict of "alive" against a
  previously confirmed death. On real evidence this is rare by construction, so
  the on-chain suite exercises the rejection branch (stake forfeited) end to
  end; the upheld branch is implemented and unit-reasoned but not reproducible
  against live web evidence.
* Timers are second-granularity wall clock. The deployed instance uses 2-second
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

`python test_deployed.py` against `0xAEb27416...0de2`:

```
71/71 checks passed
```

The suite covers: constructor validation (deposit, heartbeat and challenge
minimums), the full draft lifecycle (share validation, duplicate and owner
beneficiaries, over-allocation, activation gate), heartbeats and role checks,
top-ups, the liveness gate (claim too early is rejected), a rejected death claim
(example.com), a confirmed death claim (Wikipedia), the challenge window block,
owner veto and timer reset, third-party challenge with a forfeited stake and a
recorded challenger/URL/verdict, the 60/40 payout split as two pending
obligations, delivery confirmation and the resulting settlement, double-claim /
double-confirm / non-recipient rejection, the retry cooldown, the refund
obligation on cancel, and unknown-id behaviour for every view.

Evidence pages used (Wikipedia REST summaries keep the page small and stable):

* `https://en.wikipedia.org/api/rest_v1/page/summary/Abraham_Lincoln` -
  reports the assassination in 1865, so a death claim is confirmed.
* `https://example.com` - says nothing about any person, so a death claim is
  rejected and a liveness objection is rejected.

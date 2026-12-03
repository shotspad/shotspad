# Independent review of the IBM jobs

The verifier proves a coin's mint follows from the published bits, the sealed pool and the drand
round. It cannot prove the bits came from IBM hardware. For that, independent reviewers can be given
read-only access to the IBM Quantum instance that ran the jobs, and check IBM's own record.

## What a reviewer can check

For each sealed pool, `seals.json` names the IBM job ID. With Reader access a reviewer can open that job
on IBM Quantum Platform (or with `qiskit-ibm-runtime`) and compare:

| IBM's record | Must match |
|---|---|
| Job ID, backend, status | `seals.json` and the proof page; the backend is real hardware, not a simulator |
| Creation time | after the blockhash's block (circuit metadata), before the submit memo's block |
| Circuit metadata `solana_blockhash` | the job's blockhash in the submit memo. Part of the job input, so fixed once submitted |
| Job tags | the same blockhash. Tags can be edited later with `update_tags`, so the metadata is the stronger evidence |
| Result bitstrings | for every launched coin, its 16 shots at positions `16k..16k+15` |

```python
from qiskit_ibm_runtime import QiskitRuntimeService
job = QiskitRuntimeService(channel="ibm_quantum_platform", token=..., instance=...).job("<JOB_ID>")
print(job.backend().name, job.status(), job.creation_date, job.tags)
print(job.inputs["pubs"][0][0].metadata)                       # solana_blockhash, rule
bits = job.result()[0].data.meas.get_bitstrings()
k = <slice>; print(bits[16 * k: 16 * k + 16])                   # compare with the coin's proof.json
```

Checked on 2026-12-03 with a 32-shot test job (`dc8rnpuuqakc73dqt5ag` on `ibm_marrakesh`, not a pool job):
IBM returned both the job tags and the circuit metadata with the blockhash, and a tag search found the job.

A reviewer must never publish bits of slices that have not launched: each unused slice is a future
mint's private key. Reviewers sign that they will keep them private.

## Inviting a reviewer (instance owner)

IBM Quantum Platform runs on IBM Cloud access management. Sources:
[Invite users and manage their access](https://quantum.cloud.ibm.com/docs/en/guides/invite-and-manage-users),
[Authorization roles](https://quantum.cloud.ibm.com/docs/en/guides/authorization-roles),
[Access groups](https://quantum.cloud.ibm.com/docs/en/guides/access-groups),
[Set up your account, invited users](https://quantum.cloud.ibm.com/docs/en/guides/cloud-setup-invited).

1. Open **Access management** and the **Users** tab, then choose **Invite user**. Enter the reviewer's email.
   A user must be a member of the account before they can get access to an instance.
2. Assign the reviewer to the access group IBM created for the instance (every instance gets one),
   or to a custom group with:
   - **Reader** service role on the instance: read-only, including viewing jobs. Not **Writer**,
     which can submit jobs.
   - **Viewer** platform role on the instance, so it is listed for them.
3. The reviewer accepts the invitation and follows the invited-user setup guide, then creates their own
   API key to read the jobs.
4. Record each reviewer (name or handle they agree to publish, date of access) in this file below.

Before you assign anything, check the role names in the IBM Cloud IAM console. These steps follow
IBM's documentation and have not been tried on this project's instance yet: the IBM account does not
exist yet.

## Reviewers

None yet.

## Later

TLSNotary (https://github.com/tlsnotary/tlsn) could let anyone check a notarized transcript of IBM's API
response without account access. That is a separate, later task.

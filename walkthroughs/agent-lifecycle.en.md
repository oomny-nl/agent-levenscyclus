# What happens when the agent’s owner leaves?

[Back to the lab](../README.md) · [Recording · 64 s](agent-lifecycle.en.mp4)

Lindevoort   /   Local run · summary of checks

| Step | Event | Result | Detail |
| --- | --- | --- | --- |
| 1 | SCIM provisions the owner and team. | OK | `SCIM / owner / team` |
| 2 | The owner confirms the agent before it can read a case. | OK | `owner / agent` |
| 3 | OpenFGA refuses an unrelated case. | OK | `OpenFGA / case` |
| 4 | A team move requires confirmation and closes the old files. | OK | `SCIM / team` |
| 5 | The next action stops when the owner leaves. | OK | `active = false` |
| 6 | Expiry and overdue reviews deactivate the agents. | OK | `review / expiry` |
| 7 | The register checks its audit chain against the separate anchor. | OK | `audit / anchor` |

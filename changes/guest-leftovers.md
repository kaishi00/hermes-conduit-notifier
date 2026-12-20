### Fixes

- A guest's file upload that fails its digest check now says so when the guest app asks about it, instead of "no upload", and a file swapped for another with the same size and date is no longer sent.
- A guest's file request no longer holds up other guests' requests while its chunks are sent, and a notification request no longer holds them up while the push relay answers.
- A guest's approval notification no longer arrives before the approval prompt itself.
- A guest's files shown from one of the owner's chats stop being offered once that chat is archived or deleted in Hermes.
- A late push refusal for an old pairing no longer clears a newer pairing on the same device, and a device that left while its pairing was being claimed is not paired.
- Guest upload refusals that can pass (an unfinished upload, a full disk or budget, an unknown upload) are no longer remembered for the same request, and the daily upload budget now resets at local midnight like the daily turn cap.
- Guest uploads still waiting are swept by the guest loop's regular housekeeping, and guest offers are pruned after their keep window.
- A Private guest chat shows the owner's own messages as the owner's, not the guest's.
- A locked guest ledger no longer holds the owner's tools for several seconds before answering.

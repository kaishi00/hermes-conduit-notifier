### New and improved

- Local Live's fast model can now be given a `reasoning_effort` (for example `none`, for a model that thinks before it answers) and extra request `headers`, so a hosted provider that asks for a header or turns thinking off by request can be the fast model.
- The fast model's requests now name the plugin in their User-Agent, so providers that refuse Python's default one accept them.

### New and improved

- Local Live's fast model can be told how much to think before it answers: `reasoning_effort` in its settings, `none` for no thinking. The next Conduit apps have it as Thinking, in Local settings. Thanks to Zerosignal84.
- Local Live's fast model can be sent extra request `headers` from the config file, so a hosted provider that asks for one can be the fast model.
- The fast model's requests now name the plugin in their User-Agent, so providers that refuse Python's default one accept them.

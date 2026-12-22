### Fixes

- A chat with no title yet no longer makes the plugin search the session list
  before each tool call. Where that search is slow, tools could be refused.

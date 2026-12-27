### Fixes

- Undo works after removing many artifacts with very long paths at once. Before, Hermes could refuse the Undo as too large.
- When a file can't be edited because its name ends in a tab or a line break, the message says so. It named only a space.

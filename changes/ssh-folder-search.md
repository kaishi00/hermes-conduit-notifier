### Fixes

- On an SSH profile, Recently Changed in the Folder tab stayed empty for a
  folder with many thousands of files. It now works there, and like search it
  looks at the files nearest the top first.
- On an SSH profile, a search of a very large folder could end in an error, or
  leave things out without saying so. It now shows what it found, and says when
  it stopped early.
- On an SSH machine with BusyBox tools, such as Alpine Linux, search in the
  Folder tab never found anything inside files.

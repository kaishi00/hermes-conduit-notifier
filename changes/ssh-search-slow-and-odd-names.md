### Fixes

- On an SSH profile, a folder with an unusual control character in its name
  could show the files of a folder named almost the same in search and Recently
  Changed, or be left out of them.
- On an SSH machine that is slow to answer, search and Recently Changed in the
  Folder tab could end in an error. They now show what they found in time.
- On an SSH profile, files that hold keys or passwords no longer use up the
  results of a search by name, which could hide the files you were looking for.

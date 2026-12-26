### Fixes

- In Conduit's Folder, deleting, moving, duplicating or saving a file whose name ends in a space no longer acts on the file of the same name without the space. Before, deleting `plan.txt ` could delete `plan.txt` for good. A file with such a name can't be edited in Conduit, because Hermes reads the other one.
- In Source Control, staging, unstaging or discarding changes in a file whose name ends in a space no longer acts on the file without the space, and a repository whose folder's name ends in one is no longer taken for the one beside it.
- On an SSH profile, a folder whose name ends in a line break is no longer taken for the folder beside it, so changes and Delete from Host stay in the folder you opened.
- Moving or duplicating a link that sits outside the open folder is refused, as deleting one already was.
- Delete from Host on a slow SSH machine says how each file went instead of running out of time.
- An artifact removed twice, once with a slash after its path, comes back with one Put Back.

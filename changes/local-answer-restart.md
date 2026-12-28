### Fixes

- A restart just after another bot answered could leave the ask marked done without the answer reaching the workstream that needed it. The asking bot now saves that delivery with the answer, so the usual restart checks can find it (#2107).

### Fixes

- A plugin update no longer reports that it finished when git's settings on the host couldn't be written and the old version stayed. It fails with the reason, and works once the cause is gone.
- On Stable versions only, a `plugin.yaml` edited by hand no longer makes the plugin's update fail or skip a stable version it needs: the version now comes from the installed commit, not from the edited file.

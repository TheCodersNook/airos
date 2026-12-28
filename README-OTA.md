# AirScreen hardware-decoder pipeline patch + OTA installer

## Files to add to your GitHub repo

Copy these files into the repository, preserving paths:

- `src/airscreen/airplayd.py` (patched daemon source)
- `scripts/ota-airplay-hwdecode-fix.sh` (OTA installer)

Commit and push both to the `main` branch. The script downloads the patched daemon from GitHub Raw, checks it, syntax-compiles it, backs up the installed daemon, installs the new file, and restarts `airscreen-airplay.service`.

## OTA command on the Pi

After the commit is on GitHub, run:

```bash
curl -fsSL https://raw.githubusercontent.com/TheCodersNook/airos/main/scripts/ota-airplay-hwdecode-fix.sh -o /tmp/ota-airplay-hwdecode-fix.sh
sudo bash /tmp/ota-airplay-hwdecode-fix.sh
```

This updates only the AirPlay daemon, not the full OS image. Keep the Pi connected to power. The script makes a timestamped backup and prints a rollback command.

## Important

The source change selects UxPlay's `v4l2h264dec` hardware decoder and `videoconvert` converter separately, replacing the previous `-v4l2` option. This addresses the reported caps negotiation error, but physical Pi 3 hardware validation is still required; it cannot guarantee performance or successful decode on every kernel/GStreamer combination.

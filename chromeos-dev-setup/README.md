## Installing Chrome OS

Start with ChromeOS Flex for better hardware compatibility and a smoother experience; consider Brunch Framework later if you need Android apps.

- **[ChromeOS Flex](https://support.google.com/chromeosflex/answer/11541904):** Google's official ChromeOS variant for PCs and Macs.
- **[Brunch Framework](https://github.com/sebanc/brunch):** Community framework for running ChromeOS on PCs with Android app support.

<details>
<summary><strong>Brunch Framework settings</strong></summary>

![Brunch Framework only](brunch-framework-only.svg)

[Configuration menu](https://github.com/sebanc/brunch/blob/main/Readme/troubleshooting-and-faqs.md#brunch-configuration-menu)

**General**

- Kernel: `6.12`
- Kernel Options: `enable_crosh_sudo`, `pwa`
- Boot verbose mode: `yes`

**Lenovo ThinkBook**

- Kernel Options: `acpi_power_button` to make power button power menu work.
- Kernel Commandline Parameters: `enforce_hyperthreading=1 initcall_blacklist=ucsi_acpi_platform_driver_init modprobe.blacklist=ucsi_acpi` to fix sleep mode.

</details>

## Terminal App Settings

Open `chrome-untrusted://terminal/html/terminal_settings.html` in Chrome's address bar.

<details>
<summary>Screenshots</summary>

![Terminal App Keyboard & mouse tab](Terminal%20App%20Keyboard%20&%20mouse%20tab.png)
![Terminal App behavior tab](Terminal%20App%20behavior%20tab.png)

</details>

## Terminal App Nerd Font

References
- https://vcfvct.wordpress.com/2021/11/14/chromeos-dev-setup/
- https://www.reddit.com/r/Crostini/comments/s1dgvk/best_way_to_get_nerd_fonts_on_crostini/

`[Ctrl]+[Shift]+J` in Terminal App then paste the following.

```javascript
await term_.prefs_.set('font-family', '"JetBrainsMono Nerd Font", "JetBrains Mono"');
await term_.prefs_.set('user-css-text', '@font-face {font-family: "JetBrainsMono Nerd Font"; src: url("https://raw.githubusercontent.com/ryanoasis/nerd-fonts/master/patched-fonts/JetBrainsMono/Ligatures/Regular/JetBrainsMonoNerdFont-Regular.ttf"); font-weight: normal; font-style: normal;}')
```

## Setup Chrome OS Crostini

Open `chrome://os-settings/crostini/details` in Chrome's address bar and set up **Linux development environment** if needed.

In an **x86_64 ChromeOS Linux terminal**, paste:

```bash
sudo apt-get update && sudo apt-get install -y curl
curl -fsSL https://raw.githubusercontent.com/kkimdev/monorepo-public/main/chromeos-dev-setup/setup.bash | bash
```

It clones the repository to `~/workspaces/monorepo-public` (shallow and
sparse), installs Nix and the configuration, and upgrades Debian. Rerunning it
is safe. Maintainers end the second line with `| bash -s -- --maintainer`.

Open a new terminal after installation. Keep the checkout at this path, or
rerun `setup.bash` from its new location after moving it.

```bash
cros sync          # Pull main, upgrade Debian and Nix, then apply
cros apply         # Reapply the current checkout; running GUI services stay up
cros check         # Build without installing; say whether this machine runs it
cros audit         # Report inputs pinned too recently, downgrades, Debian security updates
cros reset         # Start inactive desktop services
cros reset --hard  # Restart desktop services (running GUI apps close)
cros clean         # Delete generations older than 14 days, collect Nix garbage, compress and deduplicate files, balance btrfs chunks
cros browse [dir]  # Open a folder in the ChromeOS browser (default: current folder)
```

`cros clean` can run for hours the first time. It rests between steps and
Ctrl-C loses nothing. Its balance step frees unallocated space, which btrfs needs
to grow. `df` hardly changes, so check `sudo btrfs filesystem usage /` for
"Device unallocated" instead.

`cros sync` requires a clean `main` branch. To contribute, create a branch in
`~/workspaces/monorepo-public`, edit, commit, and push a PR (fork if needed).
The setup does not manage your Git identity; set it once with
`git config --global user.name "…"` and `git config --global user.email "…"`.
New files must be added to Git (`git add`) before Nix can see them.

Codex reads its defaults from `~/.codex/config.toml`. The standalone
[`codex-wrapper`](../misc/codex-wrapper) is available for users who want to
restore a preferred model and reasoning effort before each launch. To opt in,
run `install -Dm755 misc/codex-wrapper ~/.local/bin/codex` from the repository
root. The wrapper reads `~/.config/codex-wrapper/default-model.toml` and
initializes it from Codex's current defaults on first use if both values exist.

`cros audit` is the "is anything wrong without a build telling me?" command. It
reads only local data, and prints two status lines with `no findings` when all
is well; it exits 1 when it reports something, so a timer can call it:

```bash
cros audit
# Cooldown shortfall (third-party inputs younger than 7 days when pinned):
# - llm-agents: 0.1 days (pinned 1e9d20f, 2026-11-22)
# Downgrades in the running generation:
# - openssl: 3.5.1 -> 3.5.0
# Debian security updates pending (1):
# - libc6
```

It does not consult advisory feeds or scan for CVEs: those map poorly onto Nix
store paths, so the noise hides the signal. Use it to notice drift and to date
an incident (`nix store diff-closures` for the generations involved), then act
with `cros sync`, `cros bump`, or by rolling the Home Manager generation back.

Per-user files live in `~/.config/cros/host/`: `host.json` is written by
`cros apply`; an optional `local.nix` Home Manager module adds personal
packages or settings without touching the repository.

<details>
<summary><strong>Maintainers</strong>: refresh dependencies for everyone</summary>

Install with `bash chromeos-dev-setup/setup.bash --maintainer` (once) to enable
update reminders. Then, periodically:

```bash
cros bump            # Pull main, update every flake input, apply, commit flake.lock (no push)
cros bump llm-agents # Or selected inputs only (llm-agents also moves nixpkgs)
cros bump --no-cooldown llm-agents  # Urgent fix: take the newest commit now
cros publish         # Push the tested commits to main for everyone
```

Third-party inputs move only to commits at least 7 days old (a cooldown that
gives a compromised release time to be found and pulled first); inputs in this
repository and the owner's own repositories update immediately.
`cros bump` prints changed inputs, package versions, and the status of the
workarounds listed in `workarounds.json`. `cros audit` reports inputs that did
enter the lock younger than the cooldown, so a `--no-cooldown` bump or a
hand-edited lock does not go unnoticed. See [DESIGN.md](DESIGN.md) for how
the setup is structured.

</details>

<details>
<summary><strong>Optional local services</strong></summary>

No configuration is needed for installation. The supervisor stays inactive
without `~/.config/local-services/process-compose.yaml`.
For personal background services, create that file and run:

```bash
systemctl --user start local-services.service
```

</details>

## SSH Key Generation & Github Registration
```bash

# https://docs.github.com/en/authentication/connecting-to-github-with-ssh/generating-a-new-ssh-key-and-adding-it-to-the-ssh-agent
ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519 -N ""
eval "$(ssh-agent -s)"
ssh-add ~/.ssh/id_ed25519

# https://docs.github.com/en/authentication/connecting-to-github-with-ssh/adding-a-new-ssh-key-to-your-github-account
# Paste the output to https://github.com/settings/keys
cat ~/.ssh/id_ed25519.pub
```

## Keyboard Backlight Timeout Config

Requires root access to ChromeOS, e.g. Brunch Framework.

<details>
<summary>Steps</summary>

Open Crosh (`Ctrl+Alt+T`), run `shell --isolated`, then:

```bash
# 24 hours in milliseconds
echo "86400000" | sudo tee /usr/share/power_manager/keyboard_backlight_keep_on_ms

sudo restart powerd
```

</details>

## Enable GPU Acceleration

Reference: https://www.reddit.com/r/chromeos/comments/1u0niv3/crostini_linux_on_chromeos_is_stuck_using/

1. Open `chrome://flags/#crostini-gpu-support`, select **Enabled**, then reboot.
2. Add user to `render` group, this is already included in [`./setup.bash`](./setup.bash)
3. Run `, glxinfo -B | grep Accelerated` and confirm `Accelerated: yes`

## Troubleshooting

### GitHub API rate limit during `cros bump`

**Symptom:** `cros bump` fails with HTTP 403 from GitHub.

<details>
<summary>Fix</summary>

Nix resolves `github:` inputs through GitHub's API, which allows 60 anonymous
requests per hour; one full `cros bump` uses about 15. If it fails with HTTP
403, create a token without scopes at <https://github.com/settings/tokens> and
give it to Nix from a file only you can read:

```bash
install -m 600 /dev/null ~/.config/nix/github-token.conf
echo "access-tokens = github.com=<token>" > ~/.config/nix/github-token.conf
```

The Home Manager-managed `~/.config/nix/nix.conf` includes that file when it
exists. For a single run, `NIX_CONFIG="access-tokens = github.com=<token>" cros bump`
also works.

</details>

### Internal Microphone Not Working in Chrome

Requires root access to ChromeOS, e.g. Brunch Framework.

**Known to affect:** ThinkBook 16 G6 IRL

**Symptom:** Selecting the DMIC manually restores the internal mic, but it
stops working again after disconnecting a Bluetooth microphone.

<details>
<summary>Fix, verification, and rollback</summary>

**Fix:** Use the installed CRAS UCM profile, which sets `FullySpecifiedUCM "1"`
and maps `Internal Mic` to the actual DMIC (`hw:sofhdadsp,6`, mixer `Dmic0`).
The default profile instead lets CRAS place the internal mic on analog PCM 0.

Open **ChromeOS crosh** (`Ctrl+Alt+T`), type `shell --isolated`, and run the following.
It skips an already applied fix, preserves the first backup, and restarts
CRAS only after a change. Playback and recording briefly stop on that restart.

```bash
sudo bash <<'SH'
set -euo pipefail
MIC_UCM_CONF=$(readlink -f /usr/share/alsa/ucm2/conf.d/sof-hda-dsp/sof-hda-dsp.conf)
if grep -Fq 'File "/conf.d/sof-hda-dsp/HiFi.conf"' "$MIC_UCM_CONF"; then
    echo "Already applied"
    exit 0
fi
test -f /usr/share/alsa/ucm2/conf.d/sof-hda-dsp/HiFi.conf
grep -Fq 'File "/Intel/sof-hda-dsp/HiFi.conf"' "$MIC_UCM_CONF"
MIC_UCM_BACKUP="$MIC_UCM_CONF.before-internal-mic"
[ -e "$MIC_UCM_BACKUP" ] || cp -p "$MIC_UCM_CONF" "$MIC_UCM_BACKUP"
trap 'cp -p "$MIC_UCM_BACKUP" "$MIC_UCM_CONF"' ERR

sed -i 's@File "/Intel/sof-hda-dsp/HiFi.conf"@File "/conf.d/sof-hda-dsp/HiFi.conf"@' "$MIC_UCM_CONF"
alsaucm -c sof-hda-dsp get '=FullySpecifiedUCM//HiFi' | grep -E '=1$'
alsaucm -c sof-hda-dsp get '=CapturePCM/Internal Mic/HiFi' | grep -E 'hw:sofhdadsp,6$'
alsaucm -c sof-hda-dsp get '=CaptureMixerElem/Internal Mic/HiFi' | grep -E '=Dmic0$'

trap - ERR
/sbin/initctl restart cras
printf 'Backup: %s\n' "$MIC_UCM_BACKUP"
SH
```

The script checks `FullySpecifiedUCM=1`, PCM `hw:sofhdadsp,6`, and mixer `Dmic0`.
A failed edit or check restores the backup without restarting CRAS.

**Verify:** Select `Internal Mic` in ChromeOS sound settings and test recording.
Then connect and use a Bluetooth mic, disconnect it, and test again without
manually changing the input. Also check the audio outputs you use.

```bash
cras_test_client --dump_s
```

The active `*` input should be `INTERNAL_MIC` on PCM `0,6` when testing the
internal mic. Device IDs may change after restarting CRAS; a USB microphone
may also be selected if connected.

**Rollback:** Restore the first backup. If the fix was applied with earlier
instructions, use the timestamped backup printed by that script instead.

```bash
MIC_UCM_CONF=$(readlink -f /usr/share/alsa/ucm2/conf.d/sof-hda-dsp/sof-hda-dsp.conf)
sudo cp -p "$MIC_UCM_CONF.before-internal-mic" "$MIC_UCM_CONF" && \
sudo /sbin/initctl restart cras
```

**Validation:** Internal mic capture and automatic return after Bluetooth
disconnect were verified on ThinkBook 16 G6 IRL on 2026-10-09. Reboot
persistence has not yet been tested. ChromeOS/Brunch updates may replace the
UCM files; recheck the active profile if the issue returns after an update.

</details>

### HDMI Audio Output Not Working

Requires root access to ChromeOS, e.g. Brunch Framework.

**Known to affect:** ThinkBook 16 G6 IRL

<details>
<summary>Fix</summary>

Reference: https://github.com/sebanc/brunch/issues/2273

1. `[Ctrl]+[Alt]+T` to open crosh terminal
2. Type `shell --isolated` then `[Enter]`
3. Copy-paste the following for one-off enabling.
```bash
CARD_NUM=$(aplay -l | grep -i "HDMI" | head -n 1 | cut -d" " -f2 | tr -d ":")
CARD_NUM=${CARD_NUM:-0}
echo "Checking status for Card: $CARD_NUM"
sudo amixer -c $CARD_NUM get IEC958
sudo amixer -c $CARD_NUM sset IEC958 on
echo "One-time activation complete for Card: $CARD_NUM"
```
4. If HDMI output is working, create a permanent Upstart job:
```bash
sudo tee /etc/init/hdmi-audio.conf > /dev/null <<'CONF'
description "Activate HDMI Audio at Boot"
author "User"
start on started system-services
stop on stopping system-services
task
script
    sleep 10
    CARD=$(aplay -l | grep -i HDMI | head -1 | sed 's/.*card \([0-9]*\).*/\1/')
    CARD=${CARD:-0}
    logger "hdmi-audio: CARD=$CARD Starting"
    /usr/bin/amixer -c $CARD sset IEC958 on && logger "hdmi-audio: amixer OK" || logger "hdmi-audio: amixer FAILED"
end script
CONF

sudo chmod 644 /etc/init/hdmi-audio.conf
sudo /sbin/initctl reload-configuration
sudo /sbin/initctl start hdmi-audio
echo "Permanent HDMI fix created"
```

To debug if it fails after reboot:
```bash
sudo grep "hdmi-audio" /var/log/messages | tail -5
```

</details>

### Touchpad initial touch delay and tap suppression

**Known to affect:** ThinkBook 16 G9 AHP (ChromeOS Flex)

**Symptom:** Delayed initial movement and unreliable taps or tap-dragging.

<details>
<summary>Fix</summary>

**Fix:** Enable automatic reapplication (preview).

1. Open `chrome://os-settings/crostini/details` in Chrome's address bar and set up **Linux development environment** if needed.
2. Open `chrome://flags/#gesture-properties-dbus-service`, select **Enabled**, then restart Chrome.
3. In Files, right-click **My files → Share with Linux**, confirm **OK**, then paste in the Linux terminal:

   ```bash
   (
     set -e
     cd "/mnt/chromeos/shared/MyFiles" 2>/dev/null || cd "/mnt/chromeos/MyFiles"
     command -v git >/dev/null || { sudo apt-get update && sudo apt-get install -y git; }
     git_metadata=$(mktemp -d)
     trap 'rm -rf "$git_metadata"' EXIT
     git clone --bare --depth=1 --filter=blob:none --single-branch --branch main \
       https://github.com/kkimdev/monorepo-public.git "$git_metadata/repo"
     rm -rf cros-touchpad
     mkdir cros-touchpad
     git --git-dir="$git_metadata/repo" --work-tree="$PWD/cros-touchpad" \
       read-tree --reset -u HEAD:chromeos-dev-setup/touchpad
   )
   ```

4. Open `chrome://extensions`, enable **Developer mode**, then **Load unpacked → My files/cros-touchpad**.

To update, rerun the same command, then click the extension's **Reload** button.
For the old preview, load the new path once. Extension files stay in ChromeOS.

**Verify:** The setup page reports both values applied. Reboot and check movement,
taps, tap-dragging, and gestures.

**Notes:** Uses Secure Shell's public development ID for crosh access; no OS
developer mode or `shell` is needed. Keep `My files/cros-touchpad`. Each Chrome
startup finds the current `Touchpad` ID and reapplies both values. This replaces
Secure Shell **dev**, including its SSH features; preserve its settings first.

<details>
<summary>Manual crosh fallback</summary>

Open crosh (`Ctrl+Alt+T`), run `gesture_prop devices`, and replace `<id>`:

```text
gesture_prop set <id> "Change Timeout" array:double:0.0
gesture_prop set <id> "Motion Tap Prevent Timeout" array:double:0.0
```

Manual changes reset when Chrome restarts; device IDs can change.

</details>

</details>

## References
- https://old.reddit.com/r/Crostini/wiki/index
- https://www.reddit.com/r/ChromeOSFlex/comments/1jp4paa/guide_bringing_android_functionality_to_chromeos/
- https://www.reddit.com/r/ChromeOSFlex/comments/swxlz8/tutorial_enable_developer_mode_on_cros/
- https://www.reddit.com/r/ChromeOSFlex/comments/1449a13/guide_reenable_chromeos_flex_developer_mode/

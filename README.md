# driftwm-bench

`bench` measures how much power, CPU and memory Wayland compositors use on a laptop. It compares
[driftwm](https://github.com/malbiruk/driftwm) with sway, niri, Hyprland and GNOME. The results are at
<https://driftwm.dev/benchmark.html>.

For each compositor it measures the watts on battery, CPU time and wakeups, GPU time, memory, graphics memory, frames
at rest, deep idle and display interrupts. It does not measure late frames, input delay or start-up time.

The compositors run one after the other, in random order, with the same scenes and settings. Each one runs as a test
user on its own virtual terminal, with the tool that tests driftwm on
[real hardware](https://github.com/malbiruk/driftwm/blob/main/dev/docs/rig.md#real-hardware).

## What it does to your laptop

Read this before you start a run.

During `bench run` and `bench night`:

- The brightness is set to half and the power profile to `balanced`. On battery, Fedora's power daemon turns that into
  `power-saver`.
- Bluetooth is blocked. In a battery run Wi-Fi is off too.
- Your user timers and your own Syncthing and Tailscale services are stopped.
- The laptop does not go to sleep when idle. Closing the lid still suspends it, and that ends the round.

`bench run --sudo` and `bench night` ask for your password once, at the start. As root they stop the waiting system
timers, `tailscaled`, `systemd-oomd`, PackageKit and fwupd. On battery they also turn off the panel dimming of the AMD
display driver.

Everything is put back when the run ends, also after a crash. After a power cut that happens at your next login. See
[How the settings come back](#how-the-settings-come-back).

**`bench night` turns the laptop off at the end, also with `--short`.** Save your work first. This also ends programs
in a detached tmux.

## What it needs

- A laptop whose built-in display has a 1920x1080 mode at 60 Hz.
- 2 GB free in your home and 2 GB in `/var/lib`.
- systemd 258 or newer. It has only been tried on Fedora, on one laptop with AMD graphics.
- `foot`, `mpv`, `ffmpeg` (Fedora package `ffmpeg-free`) and `dbus-run-session` (Fedora package `dbus-daemon`).
- The compositors to compare: sway, niri, Hyprland and GNOME Shell. One that is not installed is left out. Umbriel
  works too, but only in the `rest` part, so the results page does not have it.
- A driftwm checkout newer than 0.24.0, with a release build and its hardware test setup.

This makes the last one:

```sh
git clone https://github.com/malbiruk/driftwm
git clone https://github.com/malbiruk/driftwm-bench
cd driftwm
cargo build --release --locked
sudo install -o root -g root -m 0755 dev/rig/hw-setup /usr/local/sbin/driftwm-rig-setup
less /usr/local/sbin/driftwm-rig-setup
sudo /usr/local/sbin/driftwm-rig-setup install --for "$USER"
```

`bench` looks for the checkout in `../driftwm`. For another place, set `DRIFTWM_REPO` to its path. If the setup is
already installed from driftwm 0.24.0 or older, install it again: the old one uses more CPU than driftwm at rest.

The setup adds a system user, `driftrig`, and a sudo rule. The rule lets you start and stop the test session, and run
any command as `driftrig`, without a password. Both stay until you remove them:

```sh
sudo /usr/local/sbin/driftwm-rig-setup remove
```

## A run

1. Save your work. Log out of the desktop and of every ssh login.
2. Unplug external displays and USB devices. Leave the charger in.
3. Switch to a text login (Ctrl+Alt+F3), log in and go to this folder.
4. Run `./bench doctor`. It checks the laptop, watches the background for a minute and prints `sudo systemctl` lines
   that pause the system's timers and services, and start them again after the run. Using them is optional.
5. Run `./bench run controls --bin ../driftwm/target/release/driftwm`, then the same with `rest`, then with `battery`.
   The first run asks whether the USB devices it lists are built in. A battery run says when to pull the charger.
6. Leave the laptop alone until the time that `bench` prints. Switching to another virtual terminal stops the round.
7. If you paused the timers and services in step 4, start them again.

| Part | What it measures | Time |
|---|---|---|
| `controls` | whether the tool notices waste | 7 minutes |
| `rest` | the cost at rest, with the charger in | half an hour |
| `battery` | the watts | 2 hours |

- `--rounds N` repeats the round.
- `--tip PATH` adds a second driftwm build.
- `--short` is for trying the tool. Its numbers mean nothing.
- `--sudo` stops the timers and services for you, so the lines from `doctor` are not needed. It also turns the panel
  dimming off. With the dimming on, the watts depend on the picture and not on the compositor.

`--sudo` and `night` run code from this checkout as root. They refuse if anybody but you and root can write to that
code or to a folder above it.

## Battery rounds overnight

`./bench night --bin ../driftwm/target/release/driftwm` runs two battery rounds while you sleep, then turns the laptop
off. Charge the battery and do steps 1 to 3 from above. `--rounds N` and `--short` work here too.

A round takes a little over 2 hours and about 14.5 Wh. For another laptop, set that with `--round-wh WH`. A quarter of
the battery stays in reserve. So with a 45 Wh battery, one round needs a charge of about 60 % and two need about 90 %.

1. It checks the laptop and the charge. It refuses if somebody else is logged in or has left programs running.
2. It says that the laptop will be turned off, and asks for your password.
3. It makes the test video if there is none. This takes a few minutes.
4. It rehearses for about 6 minutes with the charger in. Check that each compositor shows the video beside a terminal.
   If driftwm fails, the night ends. If another compositor fails, it asks whether to go on without it.
5. It tells you to pull the charger. Do that and leave the laptop open.
6. After the last round it puts everything back, waits 2 minutes and turns the laptop off. Ctrl+C or the charger keeps
   it on.

Timers that come back may start jobs they missed, such as a backup. The laptop waits for these jobs, for 30 minutes at
most. Below a charge of 15 % it does not wait, and `bench` names the job that was cut off.

If a round breaks for a passing reason, such as a short sleep, the next one follows. Any other failure ends the night.

The laptop also turns off when the night ends early, so that the battery does not run empty. It stays on when:

- the charger is in,
- you stop the night with Ctrl+C,
- the night ends before it asks you to pull the charger,
- you have another login open, or somebody else is logged in or has left programs running,
- the system refuses to turn off for 5 minutes.

The last line on the screen says why. Everything it printed is in `~/.local/share/driftwm-bench/night.log`.

## How the settings come back

Before `bench` changes anything, it writes the old values to `~/.local/state/driftwm-bench/undo.json` and starts a user
unit, `driftwm-bench-restore.service`. If the run is killed, this unit puts everything back. After a power cut it does
that at your next login. If you change a setting by hand during a run, your value stays, except `power-saver` in a
battery run.

What root changed is put back by a second unit, `driftwm-bench-root.service`. PackageKit and fwupd are not started
again, because they start by themselves when something needs them.

`./bench restore` does the same by hand, and every other `bench` command does it first if a run left something behind.
If a service does not come back, `bench` prints the `sudo` line to type. A reboot helps too.

A VPN, or a Wi-Fi connection that does not start by itself, stays off until you turn it on.

## Battery scenes

- `empty`: no window.
- `terminals`: three idle terminals.
- `video`: a 1280x720 video in the middle of the screen. Some compositors hand such a video straight to the display and
  draw nothing.
- `video-beside`: the same video with an idle terminal on its left, so that every compositor has to draw. GNOME opens
  every window in the middle, so there the terminal is on top of the video.
- `video-fullscreen`: the same video on the whole screen.

Each scene is measured for 150 seconds. It counts only if every program in it has a window of the right size.

The background is black everywhere, because the light of the screen costs power. driftwm draws its dot grid on it, white
on black, so its numbers include drawing the canvas.

Two starts are extra. sway runs a second time through a copy of its program, because the kernel hides the GPU time and
memory of the original. driftwm runs once more with `[xwayland] enabled = false`, only for its memory without X11.

If the GPU is still busy with the compositor before, the next one is started again after 3 seconds, up to 4 times in
all. The results say so.

## Results

Each round is a file, `~/.local/share/driftwm-bench/<date>-<part>/round-N.jsonl`, with the laptop, the versions and all
samples. A round that broke is `broken-N.jsonl`. These files name your laptop model and the services that ran on it, so
look through them before you share them.

`./bench table FILE...` prints the files as Markdown:

- With several rounds, a value is driftwm's median plus the median difference to driftwm in the same rounds.
- `driftwm-again` is the same build a second time. Its difference shows the noise.
- A battery cell also has the watts of each round, after the colon. Two rounds of the same compositor differ by about
  0.03 W at rest and 0.1 W with video, so a smaller difference means nothing.
- A value that could not be measured shows the reason, never a zero.
- It warns when files do not belong together, for example with different power profiles.

Memory is `Pss` plus `SwapPss` of the compositor and its helpers. Graphics memory is what the driver writes to `fdinfo`.
A separate table splits the memory of `empty` into the compositor, X11 (Xwayland and xwayland-satellite) and other
helpers. To see what X11 costs driftwm, compare the sums of its two rows: memory that driftwm shares with Xwayland
counts in full for driftwm once Xwayland is gone.

## Tests

`python3 -m pytest -p no:cacheprovider tests` needs no display or GPU, but it needs the driftwm checkout.

## License

GPL-3.0, see [LICENSE](LICENSE).

# driftwm-bench

`bench` measures what Wayland compositors cost on one laptop while they show
the same scenes. It compares [driftwm](https://github.com/malbiruk/driftwm)
with sway, niri, Hyprland, GNOME and Umbriel. It counts the CPU time and
wakeups of each compositor's own threads, its GPU time, memory, graphics
memory, frames at rest, deep idle and display interrupts, and on battery the
watts. Late frames, delay and start-up are not measured.

The results are at <https://driftwm.dev/benchmark.html>.

Each compositor runs in turn, in random order, with the same settings for all.
It runs as a test user on a virtual terminal of its own, through the rig that
driftwm is tested with
([Real hardware](https://github.com/malbiruk/driftwm/blob/main/dev/docs/rig.md#real-hardware)).

## What it does to your laptop

Read this before you start a run.

During `bench run` and `bench night`:

- the brightness is set to half and the power profile to `balanced`, which
  Fedora's power daemon turns into `power-saver` once the charger is out,
- Bluetooth is blocked, and in a battery run Wi-Fi is off,
- your user timers and your own Syncthing and Tailscale services are stopped,
- the machine does not go to sleep when idle. Closing the lid still suspends
  it, and that breaks the round off.

`bench run --sudo` and `bench night` also do things as root. They ask for your
password once, at the start. Root stops the waiting system timers,
`tailscaled`, `systemd-oomd`, PackageKit and fwupd. While the charger is out it
also turns off the panel dimming of the AMD display driver.

Everything is put back when the run ends, also if it crashes or is killed.
After a power cut that happens at your next login.
[How the settings come back](#how-the-settings-come-back) has the details.

**`bench night` turns the laptop off at its end, also with `--short`.** Save
your work before you start it. The power-off also ends what you left running
in a detached tmux.

## What it needs

- A laptop with one built-in display that has a 1920x1080 mode at 60 Hz.
- 2 GB free, both in your home and in `/var/lib`.
- systemd 258 or newer. It has been tried only on Fedora, on one laptop with
  AMD graphics.
- `foot`, `mpv`, `ffmpeg` (Fedora package `ffmpeg-free`) and
  `dbus-run-session` (Fedora package `dbus-daemon`).
- The compositors to compare, as their packages install them: sway, niri,
  Hyprland, GNOME Shell and Umbriel. A missing one is left out, and the run says
  so. Umbriel is measured only in the `rest` part.
- A driftwm checkout newer than 0.24.0, with a release build and the rig's
  hardware setup.

This sets up the last one:

```sh
git clone https://github.com/malbiruk/driftwm
git clone https://github.com/malbiruk/driftwm-bench
cd driftwm
cargo build --release --locked
sudo install -o root -g root -m 0755 dev/rig/hw-setup /usr/local/sbin/driftwm-rig-setup
less /usr/local/sbin/driftwm-rig-setup
sudo /usr/local/sbin/driftwm-rig-setup install --for "$USER"
```

`bench` looks for the checkout in `../driftwm`, next to this one. For another
place, set `DRIFTWM_REPO` to its path.

The rig watches which virtual terminal is on the screen. In driftwm 0.24.0 and
older that watcher costs more CPU than driftwm at rest. If you set the rig up
from such a checkout, install it again from a newer one.

The setup adds a system user, `driftrig`, and a sudo rule that stays until you
remove it. The rule lets you start and stop the test session, and run any
command as `driftrig`, without a password. This takes all of it away again:

```sh
sudo /usr/local/sbin/driftwm-rig-setup remove
```

## A run

1. Save your work. Log out of the desktop and of every ssh login.
2. Unplug external displays and USB devices. The charger stays in.
3. Switch to a text login (Ctrl+Alt+F3), log in and go to this folder.
4. Run `./bench doctor`. It checks the machine, watches the background for a
   minute and prints the `sudo systemctl` lines that pause the system's timers
   and services, and start them again after the run. Typing them is optional.
5. Run `./bench run controls --bin ../driftwm/target/release/driftwm`, then the
   same with `rest`, then with `battery`. The first run asks you to confirm
   that the USB devices it lists are built in. A battery run tells you when to
   pull the charger, and starts once it is out.
6. Leave the machine alone until the time `bench` prints. Switching to
   another VT stops the round.
7. Type the `sudo systemctl start` line if `doctor` printed one.

`controls` takes about 7 minutes, `rest` half an hour and `battery` 2 hours.

`--tip PATH` adds a second driftwm build, and `--rounds N` repeats the round.
`--short` is for trying the tool: its numbers mean nothing.

With `--sudo` the lines from `doctor` are not needed: root stops the same
timers and services, and turns the panel dimming off. With the dimming on, the
driver dims the panel on dark pictures, and the watts follow the picture
instead of the compositor.

Root starts from this checkout. So `--sudo` and `night` refuse if anybody but
you and root can write to that code or to a folder above it.

## Battery rounds overnight

`./bench night --bin ../driftwm/target/release/driftwm` runs two battery rounds
while you sleep and then turns the laptop off. Get ready as in steps 1 to 3,
with the battery charged. `--rounds N` and `--short` work as in `bench run`,
and `--round-wh WH` tells it what a round takes if 14.5 Wh is wrong.

A round with six compositor entries takes a little over 2 hours. On a 45 Wh
battery, of which a quarter stays in reserve, one round needs a charge of about
60 % and two need about 90 %. With a charge limit of 80 %, use `--rounds 1`.

1. It checks the machine and the charge. It refuses if somebody else is logged
   in or has left programs running after a logout, since the power-off could
   cost them unsaved work. A refusal changes nothing.
2. It says that the laptop will be turned off, and asks for your password.
3. It makes the test video if there is none, which takes a few minutes.
4. It runs a rehearsal of about 6 minutes with the charger in. Each compositor
   also shows the video beside a terminal, so watch that both are there. If
   driftwm fails in it, the night ends there. If another compositor fails, it
   asks whether to go on without it. The table then says why it was left out.
5. It tells you to pull the charger. Do that and leave the laptop open.
6. After the last round it puts everything back, waits 2 minutes and turns the
   laptop off. Ctrl+C or the charger keeps it on.

Timers that come back start at once what they missed during the night, such as
a backup. The power-off waits until these jobs are done, for 30 minutes at
most. Below a charge of 15 % it does not wait. A job that still runs then is cut
off, and `bench` names it.

A round that breaks for a passing cause, such as a short sleep, is followed by
the next one. Any other failure ends the night.

Once it has asked for the charger to come out, every end of the night turns
the laptop off as in step 6, so that it does not run empty. If a setting
cannot be put back within 2 minutes, the laptop goes off without it. The next
login puts it back.

The laptop stays on when:

- the charger is in,
- you stop the night with Ctrl+C, at any point,
- the night is refused or fails before it asks for the charger to come out,
- you have another login open, or somebody else is logged in or has left
  programs running, since unsaved work may be there,
- the system refuses to turn off for 5 minutes.

The last line on the screen then says why. All that it said, with the reason a
night ended, is in `~/.local/share/driftwm-bench/night.log`.

## How the settings come back

Before it changes anything it writes the old values to
`~/.local/state/driftwm-bench/undo.json`, and starts a user unit,
`driftwm-bench-restore.service`, that watches the run. If the run is killed,
the unit puts everything back. After a power cut, it does that at your next
login. A setting you change by hand during the run stays as you set it. Only
`power-saver` in a battery run is taken for the power daemon's doing.
`./bench restore` does the same by hand, and every other `bench` command does
it first if a run left something behind.

The part with root's rights is a second unit, `driftwm-bench-root.service`.
When the run ends or is killed, that unit starts the services again and puts
the dimming back. PackageKit and fwupd start by themselves when something
needs them. If a service does not come back, `bench` prints the
`sudo systemctl start` line for it, and `bench restore` prints the line that
puts back what a dead unit left. A reboot does the same. If that unit ends
during a round, the round does not count and the run stops.

A VPN, or a Wi-Fi connection that does not start by itself, has to be brought
up by hand.

## Battery scenes

- `empty`: no window.
- `terminals`: three idle terminals.
- `video`: a 1280x720 video in the middle of the screen, nothing else. Some
  compositors hand such a video to the display as it is and draw nothing.
- `video-beside`: the same video with an idle terminal in the free strip at its
  left, so that everybody has to draw. GNOME opens every window in the middle,
  so there the terminal stands on the video.
- `video-fullscreen`: the same video over the whole screen.

Each scene is counted for 150 seconds. A scene counts only if every program in
it has a window of the right size. For sway, whose GPU time and memory the
kernel hides, all scenes are shown once more by a copy of the program.

driftwm starts once more per round with `[xwayland] enabled = false`, for its
memory without X11. That start gives no other number.

## The same for every compositor

Each compositor shows a plain black background, since the light of the screen
costs power. driftwm draws its dot grid on it, white on black, so that drawing
the canvas is in its numbers.

If a compositor finds the GPU still busy with the one before it, it is started
again after 3 seconds, up to 4 times in all. The results say so, with the line
of its log. Any other failure counts as one.

## Results

Each round goes to
`~/.local/share/driftwm-bench/<date>-<part>/round-N.jsonl`: the machine, the
versions, and every sample with its raw counters. A round that broke off is
kept as `broken-N.jsonl`.

These files name the model of your laptop and the background services that ran
on it. Look through them before you share them.

`./bench table FILE...` prints the files as Markdown. With several rounds, each
value is driftwm's median plus the median difference to driftwm in the same
rounds. `driftwm-again` is the same build a second time, so its difference
shows the noise. The table warns when files of one part do not belong together:
another power profile, the panel dimmed in some of them only, or the system's
background work stopped (`--sudo`, `night`) in some of them only. A value that
could not be measured shows the reason, never a zero.

A battery cell also gives the watts of each round behind the colon. Two rounds
of the same compositor lie about 0.03 W apart at rest and 0.1 W with video, so a
smaller difference means nothing. A scene that some of the files lack is judged
by the others alone, and the table says so.

Memory is `Pss` plus `SwapPss` of the compositor and its helpers. Graphics
memory is what the driver writes to `fdinfo`. Both are read at the end of the
window, after the CPU counters. A table of its own splits the memory of `empty`
into the compositor itself, X11 (Xwayland and xwayland-satellite) and helpers,
which are all its other processes. driftwm's start without X11 has a line below
it. Compare its sum with the sum of driftwm's row: what driftwm shares with
Xwayland counts for driftwm in full once Xwayland is gone.

## Tests

`python3 -m pytest -p no:cacheprovider tests` needs no display or GPU. It runs
against a fake machine whose tools refuse, hang and fail on demand. It copies
the rig's rules from the driftwm checkout, so that has to be there too.

## License

GPL-3.0, see [LICENSE](LICENSE).

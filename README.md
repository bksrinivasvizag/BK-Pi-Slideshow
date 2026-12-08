# Pi Zero Slideshow

## Download Pi Zero Slideshow 1.0.0

[bk-pi-slideshow-1.0.0.tar.gz](https://github.com/bksrinivasvizag/BK-Pi-Slideshow/releases/download/v1.0.0/bk-pi-slideshow-1.0.0.tar.gz): copy it to the Pi, unpack it with `tar xzf bk-pi-slideshow-1.0.0.tar.gz`, and run `sudo sh install.sh` inside the unpacked folder (details under **Install on the Pi**). Newer versions are on the [Releases page](https://github.com/bksrinivasvizag/BK-Pi-Slideshow/releases/latest).

A standalone HDMI photo player for Raspberry Pi Zero 2 W. Uses Python's standard library, mpv and Raspberry Pi OS Lite (64-bit). A phone or PC on the same LAN or private VPN supplies the control screen. HDMI playback runs locally, including when Wi-Fi is offline.

## Install on the Pi

In Raspberry Pi Imager, select Raspberry Pi Zero 2 W and Raspberry Pi OS Lite (64-bit). Configure Wi-Fi and a login before writing the microSD card. Keep the default KMS graphics configuration, connect the TV using mini-HDMI, and boot the Pi. Copy this entire folder to the Pi and run `sudo sh install.sh` inside the folder. The player needs the display available for its own use. This installer enables automatic startup.

Open `http://<Pi-IP>:8080` on a trusted LAN or encrypted VPN. The page asks for the player password. A fresh installation gets a random password, which the installer prints at the end. Read it again on the Pi with `sudo cat /var/lib/pi-zero-slideshow/admin-password`. A player still on the old default password `image` shows a warning bar until the password is changed. Use an encrypted VPN for off-site access.

The control page has the look of BK Audio Player: a top bar with the player's name, and a **Settings** dialog with one section open at a time.

### Sign-in, phone remote and Companion

- **Full page** (`/`): the player password. Signing in keeps this browser signed in for 30 days. **Settings › This Pi › Player password** changes the password or signs this browser out; signing out also ends that browser's session on the Pi, so a copied cookie stops working. Changing the password signs out every other browser and makes a new remote key. The phone remote's key is shared by every phone that has it: make a new key to cut a phone off.
- **Phone remote** (`/phone/`): the remote key. Scan the QR code in **Settings › Phone, tablet and Companion**, or type the key on the phone. The remote changes the picture, pauses, mutes and, when the Pi has no internet time, sets its clock. Settings and uploads need the password.
- **Companion** (Generic HTTP): `http://<Pi-IP>:8080/api/next?k=<key>`, also `prev` and `playpause`.
- A remote key has 4 to 20 letters or numbers, as it goes into links and QR codes.
- After 10 different wrong passwords or keys in 15 minutes, a device must wait 15 minutes.
- `/phone` without the closing slash goes to `/phone/`, keeping the key.

The page answers only to the Pi's IP addresses, `localhost`, its hostname and `hostname.local`. To use another name, such as a DNS name on your router, put it on its own line in `/var/lib/pi-zero-slideshow/allowed-hosts` and restart the player.

### Network and Wi-Fi

**Settings › Network** sets how the Pi gets its address: **Automatic (DHCP)** or a **Fixed address** with network size, router and DNS. After **Apply** the page waits for the Pi at its new address and opens there by itself, signed in. That page keeps the change. If nobody opens the page at the new address within 3 minutes, the Pi goes back to its old settings. The same happens if the Pi restarts before then (`pi-slide-net-restore.service`).

The **Wi-Fi** part searches for networks, joins one (also a hidden network), switches between saved networks, forgets one, and turns Wi-Fi off and on. Turning Wi-Fi on asks for the country, as Raspberry Pi OS keeps Wi-Fi off until the country is set.

### The clock

The Zero 2 W has no clock battery, so without internet time it starts with the wrong date. **Scheduled pictures therefore start only while the clock can be believed**, which is when any of these is true: the Pi has internet time; a phone or computer has set its clock since the Pi started; or a real-time clock module is fitted. Otherwise the schedule is held, not changed or removed, the normal slideshow keeps playing, and the page and the phone remote say why. The schedule starts working the moment the clock can be believed.

When the Pi cannot be believed, the page and the phone remote show **The Pi doesn't know today's date** with a button to set the Pi's clock from the phone or computer. **Settings › This Pi** has the same button and **Sync time now**. A clock set from a device counts until the Pi restarts; after a restart without internet it needs setting again. For a Pi that is often offline, add a DS3231 real-time clock module (`dtoverlay=i2c-rtc,ds3231` in `/boot/firmware/config.txt`). The player then saves the time to it whenever the clock is set, and the schedule no longer waits.

## Play photos

Upload JPEG or PNG images, choose 1–3600 seconds per image (**Settings › Slideshow playback**), and select filename order or shuffle. A changed collection rebuilds the playlist within about five seconds. With no images the app waits for the first upload and the TV stays blank. Images sized for the TV, typically 1920 × 1080, keep decoding memory and upload times lower. A picture can be up to 32 MiB and a music file up to 128 MiB; the page checks the size before it sends a file and says which files it skipped. File uploads with the same name replace their previous copy. Upload and select a music file to play it on repeat with the photos. If the chosen or scheduled picture is removed from the Pi's card, the slideshow plays instead.

### Pictures and music on the page

Each picture in the list has four buttons: **Show now** (a choice lasts until midnight, then the slideshow plays again), **Schedule**, **Hide** or **Unhide** (a hidden picture is left out of the slideshow but can still be shown), and **Delete**. A picture that has a schedule cannot be deleted until the schedule is cancelled. On a phone remote, tap a picture to show it. **Settings › Background music** lists the music files, each with **Delete**; deleting the chosen track stops the music.

### Screen and sound

**Settings › Screen (HDMI)** chooses the HDMI port (Automatic unless a specific connector is needed), picture size (**Fit** shows the whole picture, **Fill** crops the edges, **Stretch** fills the screen), horizontal or vertical screen with the way up, the sound card (the system's default output unless changed) and the volume, which changes while the music plays. Changing the port, size or way up restarts the picture player for a moment.

### Picture scheduler

**Settings › Picture scheduler** shows a chosen picture at set times. Pick the picture, add one or more start times (each with an optional end time; without one the picture stays for the current slide interval, and an earlier end time means the next morning), then choose when: **Every day**, **Today only**, **A date**, or **Selected days**. **After the end time** either resumes the slideshow or keeps the picture until midnight. Entries cannot overlap. While a scheduled picture is on the TV the page cannot change what is shown, and the music stops; cancel the entry to take over. Times are in the Pi's time zone, shown on the page. The page lists the scheduled pictures, each with a cancel button, and the TV panel shows the next one. Scheduled pictures wait for a clock that can be believed, as described in [The clock](#the-clock).

### When the TV shows nothing

The page shows **The TV player has a problem** when the picture or music player stops by itself or cannot start (for example mpv is missing, a file is damaged, or the chosen HDMI port is wrong). The player is then started again every few seconds, and the message stays for two minutes after it was last seen. The same text is in the log: `journalctl -u pi-zero-slideshow -b`. With no pictures the TV is blank by design.

### Restart and shut down

**Settings › This Pi › Restart and shut down** has **Restart player**, **Reboot Pi** and **Shut down Pi**. On the Pi itself, `sudo systemctl restart pi-zero-slideshow` restarts only the player.

Local folders are `/var/lib/pi-zero-slideshow/images` and `/var/lib/pi-zero-slideshow/music`. Only files directly inside those folders appear. The page shows small copies (640 pixels wide), which the player makes once per picture with mpv and keeps in `/var/lib/pi-zero-slideshow/thumbs`.

## Update one file from a NAS

Open the control page on a device that can browse the NAS share. Choose **Update from NAS…** and select a supported picture or music file. The browser sends the file through the existing streaming upload. A successful transfer replaces the local file with the same name or adds it to the library. The Pi needs no NAS mount or polling timer for this option.

## Optional NAS import

Mount a NAS share on the Pi using your existing SMB/NFS setup. Grant the service user `pi-slideshow` read access. ZeroTier can provide the network connection for an off-site share. Add these two lines to `/etc/default/pi-zero-slideshow-import`, adjusted to match your mounted share:

```ini
NAS_MOUNT=/mnt/photos
NAS_IMAGES=/mnt/photos/Slideshow
```

Run `sudo systemctl start pi-zero-slideshow-import.service` for the first copy, then `sudo systemctl enable --now pi-zero-slideshow-import.timer`. Every 15 minutes the importer copies new or changed top-level JPEG and PNG files. It keeps local images when the network drops or the source removes a file. Imported photos replace local photos of the same name. The import service requires an actual mount at NAS_MOUNT.

## Development

Run `python -m unittest -v` from this folder. To preview the control page on Windows without HDMI use `python app.py --data ./preview-data --host 127.0.0.1 --web-only` and open `http://127.0.0.1:8080`. The password is in `preview-data/admin-password`. Network, Wi-Fi, the clock, QR codes and small copies of pictures work on the Pi only; the preview says so instead.

Validate HDMI output, memory use, boot playback, offline operation, optional audio, the network and Wi-Fi changes, setting the clock and the small copies of pictures on a physical Zero 2 W before field deployment.

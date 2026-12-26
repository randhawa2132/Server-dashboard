![Home server dashboard on a wide screen and on a portrait photo frame](docs/banner.png)

# Home server dashboard

One web page for your whole home server: usage, temperatures, apps, updates, backups and errors, with buttons to restart things. It is a single Python file with nothing else to install, and it doesn't need root.

![Dashboard](docs/dashboard.png)

It works on a PC, a phone, or a spare tablet or [photo frame](docs/photo-frame.md) on the wall.

| Portrait | Control page | Memory details |
|---|---|---|
| ![Portrait](docs/portrait.png) | ![Control](docs/control.png) | ![Memory](docs/memory.png) |

All pictures show made-up data.

## What it shows

- CPU, memory, disk, network traffic and temperatures, with graphs for the last hour, day and week
- GPU usage, memory and temperature (NVIDIA, or AMD where Linux reports it)
- What is using your memory and disk
- Docker containers, and whether each of your apps is up, using [Uptime Kuma](#uptime-kuma-see-if-your-apps-are-up) (optional)
- Updates for Ubuntu, snaps, Docker images, and npm and Python projects, checked once a day
- Backup jobs from your crontab, USB drives and the newest backup files
- Recent system errors, and each time the server was off

The **Control** page can restart, stop and start your containers and your own services, and run your backup jobs. It needs a password. Updates are only listed, never installed.

## What you need

- Ubuntu 24.04. Other Linux systems with systemd and Python 3.9 or newer may work, but they are untested.
- Optional: Docker, an NVIDIA driver (`nvidia-smi`), and Uptime Kuma. [How to set up Uptime Kuma](#uptime-kuma-see-if-your-apps-are-up)

## Setup

Run these **on the server**, as your normal user, not root.

**1. Download**

```bash
git clone https://github.com/randhawa2132/server-dashboard.git
cd server-dashboard
cp server-dashboard.py ~/
```

**2. Add your settings (optional)**

```bash
mkdir -p ~/.config/server-dashboard
cp settings.env.example ~/.config/server-dashboard/settings.env
cp links.example.json ~/.config/server-dashboard/links.json
```

Edit `settings.env` for Uptime Kuma, your time zone or a different port. Edit `links.json` to choose the app buttons on the Control page.

**3. Set the Control password**

```bash
python3 ~/server-dashboard.py --set-password
```

Use one you don't use anywhere else, because the page is not encrypted. Skip this step if you only want to look at the dashboard. The buttons then stay locked.

**4. Start it, and keep it running after restarts**

```bash
mkdir -p ~/.config/systemd/user
cp server-dashboard.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now server-dashboard
sudo loginctl enable-linger $USER
```

**5. Open it**

Go to `http://YOUR-SERVER-IP:3002` from any device on your network. `hostname -I` shows the server's address.

If the page doesn't load and you use the UFW firewall, allow your home network. Change `192.168.1.0/24` to match yours:

```bash
sudo ufw allow from 192.168.1.0/24 to any port 3002 proto tcp
```

## Extra permissions

| To see | Run once, then restart the server |
|---|---|
| Docker containers | `sudo usermod -aG docker $USER` |
| All system errors | `sudo usermod -aG systemd-journal $USER` |

Being in the `docker` group gives that user the same power as root. Only add it if you are fine with that.

## Uptime Kuma: see if your apps are up

The **Apps** card gets its data from [Uptime Kuma](https://github.com/louislam/uptime-kuma), a free, separate app that checks your apps and can alert your phone. The dashboard works without it, but then the Apps card only shows Docker.

**1. Install it** (needs Docker)

```bash
docker run -d --restart=always -p 3001:3001 -v uptime-kuma:/app/data --name uptime-kuma louislam/uptime-kuma:2
```

If you already have Uptime Kuma, skip this step.

**2. Create your login**

Open `http://YOUR-SERVER-IP:3001` right away and create the admin account. If it asks for a database, choose SQLite, which is the simple option.

**3. Add your apps**

Click **Add New Monitor** once for each app:

- **Monitor Type:** HTTP(s)
- **Friendly Name:** the name you want to see on the dashboard
- **URL:** the app's address, for example `http://192.168.1.50:8096`

Use the server's IP address, not `localhost`. Inside Docker, `localhost` means the Uptime Kuma container itself.

If an app only opens for signed-in users, a normal check may show it as down. For that app you can use the **Push** type: Uptime Kuma gives you a web address, and a small job on your server opens it every minute to say "I'm alive". Keep that address private.

**4. Make a status page**

1. Go to **Status Pages > New Status Page**.
2. Enter a name, and use `home` as the slug.
3. Add a group, add all your monitors to it, and save.

Only monitors on this page show up on the dashboard. Anyone on your network can open the status page without logging in.

**5. Connect the dashboard**

If you haven't made the settings file yet, do step 2 of the setup first. In `~/.config/server-dashboard/settings.env`, remove the `#` in front of these two lines:

```
KUMA_URL=http://127.0.0.1:3001
KUMA_SLUG=home
```

Then restart the dashboard:

```bash
systemctl --user restart server-dashboard
```

Your apps appear within about 20 seconds.

**6. Get alerts on your phone (optional)**

In Uptime Kuma, go to **Settings > Notifications** and add one, such as [ntfy](https://ntfy.sh), Telegram or email. With the public ntfy.sh service, pick a topic name nobody can guess, because anyone who knows it can read your alerts.

Uptime Kuma runs on the same server, so it can't alert you when the whole server is off. The dashboard screen turns red when that happens.

**If the card says "Uptime Kuma isn't answering"**, check that this opens on the server, and that the slug matches:

```bash
curl -s http://127.0.0.1:3001/api/status-page/home | head -c 200
```

## Backups

The dashboard finds lines in your crontab that contain the word `backup`. The text after ` # ` becomes the name:

```
30 3 * * * /home/you/backup.sh >> /home/you/backup.log 2>&1 # photos-backup
```

It does not create backups for you. The button runs the job you already have.

## On a photo frame or tablet

<img src="docs/photo-frame.jpg" width="300" align="right" alt="The dashboard on a real 10-inch Frameo photo frame, in light mode">

**Android photo frame (Frameo and similar):** follow the [photo frame guide](docs/photo-frame.md). It shows how to connect the frame with `adb`, open the dashboard full screen, and start it by itself after a restart.

**Tablet:** open the page in its browser and keep the screen on while charging.

To turn the picture sideways, use **Control > Screen > Rotate**.

<br clear="right">

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `DASH_HOST` | found automatically | Address to listen on |
| `DASH_PORT` | `3002` | Port |
| `KUMA_URL` | empty | Uptime Kuma address |
| `KUMA_SLUG` | `home` | Uptime Kuma status page |
| `DASH_UPDATE_HOUR` | `3` | Hour of the daily update check |
| `DASH_TZ` | server time zone | For example `America/Toronto` |

After a change, run `systemctl --user restart server-dashboard`.

## Security

- **Keep it on your home network.** Don't forward the port or put it on the public internet. For access away from home, use a VPN.
- **Anyone on your network can view the page without a password.** That includes app names and system error messages. The password only protects the buttons.
- The password is stored as a scrypt hash. Five wrong tries lock the login for 5 minutes, and Control locks itself after 30 quiet minutes.
- Buttons only work on your own containers, services and backup jobs. The page can't run any other command.
- **What leaves your network:** once a day, the update check asks Ubuntu, Docker registries, npm, PyPI and [OSV](https://osv.dev) about the packages and images you use. There is no tracking.

## If something is wrong

```bash
systemctl --user status server-dashboard
journalctl --user -u server-dashboard -n 30 --no-pager
```

## Remove it

```bash
systemctl --user disable --now server-dashboard
rm ~/server-dashboard.py ~/.config/systemd/user/server-dashboard.service
rm -r ~/.config/server-dashboard ~/.local/share/server-dashboard
```

## License

[MIT](LICENSE)

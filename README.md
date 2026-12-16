# comfy-on-tap

**ComfyUI that is always on, with a GPU you rent only when you need it.**

Website: [comfyontap.com](https://comfyontap.com)

ComfyUI runs all the time on a small home server without a GPU. You build and save workflows there whenever you like. When you
want to generate, you press a power button in ComfyUI. comfy-on-tap rents a GPU on [CloudRift](https://www.cloudrift.ai), sets it
up and connects it, and **Run** then works on that GPU. Results are saved on your server. When you stop working, the GPU is
terminated, so you stop paying.

```
 your computer (browser)          your server (Docker, no GPU)                   CloudRift (rented on demand)
 ┌──────────────────┐           ┌───────────────────────────────────┐   SSH    ┌──────────────────────────┐
 │ ComfyUI          │──:8188──► │ ComfyUI (CPU)                     │  tunnel  │ GPU VM                   │
 │ control panel    │──:8190──► │  ├ bridge: Run ─► GPU, results ◄─ │◄───────► │ ComfyUI, models, the same│
 └──────────────────┘           │  └ power button                   │ (no open │ custom nodes             │
                                │ controller: rents, sets up,       │  ports)  └──────────────────────────┘
                                │  watches balance and idle time    │
                                └───────────────────────────────────┘
```

- **Power button in ComfyUI** with a list of the GPUs that are free now, with memory, price and location.
- **Missing models are fetched for you.** If a workflow links its models, as the official templates do, pressing Run downloads
  them to the GPU first.
- **Same custom nodes on both sides.** The nodes on your server are copied to the GPU at every start.
- **Spending guards** that run on your server, not in a browser tab (see below).

## Status

Early, and built for one household first. What has been tried so far:

| GPU | Price then | Ready after | Tried |
|---|---|---|---|
| V100 16 GB | $0.25/h | 3.4 to 3.9 min | SDXL image (20 s), short H.264 clip |
| RTX PRO 6000 96 GB | $1.95/h | 2.8 min | Z-Image Turbo (7 s) |
| RTX 4090 24 GB | $0.39/h | 29 min (one start), then 1.3 min resumed from its saved disk | Z-Image Turbo (25 s) |

Be aware:

- It works **only with CloudRift**.
- This version has been installed from scratch on one server and used with rented **V100s**: log in, turn on, download a model,
  make an image, turn off. Saved disks, the other two GPUs and the video clip were tried only on the private version this was made
  from, and changing the cutoff only in tests.
- **The idle guard and the balance guard have each ended one real session on their own.** The failed-setup and session-limit
  guards are covered only by automated tests. Keep an eye on your first few sessions.
- Large video models (Wan 2.2 14B, LTX) and the L40S have not been tried.
- Resuming from a saved disk has worked once, on the private version with the same code: an RTX 4090 was ready in 1.3 minutes with its
  20 GB of models, 16 hours after it had been turned off.

## What protects your money

| Guard | What it does |
|---|---|
| Balance floor | Checks your CloudRift balance every minute and terminates the GPU before it can fall below your cutoff: **$5** unless you change it, and as low as $0.01. Below it, the GPU cannot be turned on. |
| Early warning | Warns **$2.50** above the cutoff ($7.50 by default), with the minutes left. |
| Idle guard | Terminates the GPU after **30 minutes** without work, with a warning 5 minutes before. **Hold** pauses it. |
| Failed setup | Terminates a GPU whose setup failed after 10 minutes, so you have time to retry. |
| Unreachable GPU | Gives up on a machine that does not answer within 10 minutes, and can try another. |
| Leftovers | Terminates any instance it started and lost track of. Your other CloudRift instances are only reported. |
| Session limit | Optional maximum length (`MAX_SESSION_HOURS`, off by default). |

To change the cutoff, use the balance card in the control panel, or **Change** in the power button's menu. A lower cutoff allows for
longer runtime, but leaves less room if CloudRift's figures lag behind or cannot be read for a while. You are cautioned before
saving one that leaves less than $0.50 to work with.

> **The guards only work while your server is running and online.** If it loses power or its connection while a GPU is on, nothing
> turns the GPU off until it is back. Keep only as much in your CloudRift account as you are prepared to lose, and be careful with
> any automatic top-up. This software comes without warranty: you pay your own CloudRift bill.

## Install

You need a Linux computer, a rented Linux server (VPS) or a Mac. It needs no GPU, but about 15 GB of disk space. Open a terminal on it and
paste this line:

```bash
curl -fsSL https://comfyontap.com/install.sh | bash
```

It checks for [Docker](https://docs.docker.com/get-started/get-docker/) and offers to install it on Linux; on a Mac, install Docker Desktop
first. It then asks who may open the pages, downloads comfy-on-tap to `~/comfy-on-tap` and starts it. It asks before it changes anything
outside that folder. You can [read the script](install.sh) first.

| Where | Good to know |
|---|---|
| Linux at home | The best place: it is always on. Intel, AMD and ARM processors; tested on Debian and Ubuntu |
| VPS | Choose "only this computer". The installer then shows the line that opens the pages on your own computer, safely through SSH |
| Mac | **While the Mac sleeps, nothing can turn your GPU off, and it keeps costing money.** Turn it off before you close the lid. Installing, updating and renting a GPU are tested on an Apple Silicon Mac with 8 GB and Docker Desktop's normal settings |

You also need a [CloudRift](https://www.cloudrift.ai) account with some balance: with the default settings, about $5.10 to start the cheapest
GPU and $6 for an RTX PRO 6000.

Then **open the control panel right away**. Your browser warns you first, see [The warning in your browser](#the-warning-in-your-browser):

1. Log in with the password **Gustav**. It only works for this first login.
2. Choose your own password. Until you do, nothing else opens, for anybody.
3. Add your CloudRift API key. The page explains where to get one, checks it and saves it.

<details><summary>Without the installer</summary>

With [Docker and the compose plugin](https://docs.docker.com/engine/install/) already there:

```bash
git clone https://github.com/thebattlewithin/comfy-on-tap.git
cd comfy-on-tap
./setup.sh
```

</details>

### The warning in your browser

Both pages use https, so passwords and keys travel encrypted. The certificate is made by your own server, and no company vouches for it.
That is why your browser says the connection is "not private" or "a potential security risk", once for each of the two pages. It is expected
here, so go on:

| Browser | Click |
|---|---|
| Firefox | Advanced > Accept the Risk and Continue |
| Chrome, Edge | Advanced > Proceed |
| Safari | Show Details > visit this website |

To be sure that it is your server, compare the SHA-256 fingerprint that the browser shows with the one `setup.sh` printed. The certificate
lasts more than two years and stays the same when you update, so the warning does not come back. **If it does come back** and you did not
install again or change the server's name, stop and find out why.

Do you have a web server with a real certificate? Set `HTTPS=0` in `config.env`, put your `https://` addresses in `COMFY_PUBLIC_URL` and
`CONTROLLER_PUBLIC_URL`, run `./setup.sh`, and point your web server at ports 8188 and 8190.

### Settings

The **Settings** button in the control panel has:

| Setting | What it does |
|---|---|
| CloudRift API key | Needed to rent a GPU. It is checked before it is saved and never shown again. While a GPU is on, only a key of the same account is accepted, because another one could not turn it off |
| Spending limits | The highest price per hour for the **Auto** choices, and the longest time a GPU may stay on |
| Hugging Face and Civitai tokens | Only for models you have to log in for |
| Password | Changes the control panel password and logs everybody else out |

**Creator mode**, for streams and tutorials: tick it next to the balance, in the control panel or in ComfyUI's power menu. Both then
show `$*****.**` instead of your balance, also in alerts, messages, the log, `gustav-tap` and the Mac notifications. Prices, the cost of a
session and your cutoff stay visible. It cannot hide anything on CloudRift's own website, so do not open their console on a stream. Alerts
sent through `NTFY_URL` keep the real amounts.

What you save there is used instead of `config.env`, which has the rest of the settings. Forgot the password? It is in
`data/controller/secrets/panel_password` on the server. You can also put a new one there; it applies at once.

## Use

1. Open ComfyUI at `https://YOUR-SERVER:8188` and load a template or your own workflow.
2. Click the **power button** in the top bar, log in, pick a GPU and click **Turn on**. The list has only what can be
   rented now. The button is amber while the GPU starts and green when it is ready. See [While the GPU starts](#while-the-gpu-starts).
3. Press **Run**. Missing models that the workflow links to are downloaded first, then it runs.
4. Results appear in ComfyUI and are saved on the server in `data/output/cloudrift/`.
5. Click the power button, then **Turn off**. If you forget, the idle guard does it.

The control panel at `https://YOUR-SERVER:8190` also shows the log, costs and alerts, and can preload the models of official
templates while the GPU starts.

### While the GPU starts

Starting takes **a few minutes, and on a slow machine up to half an hour**. A whole computer is rented, boots, and gets ComfyUI and PyTorch
installed. The menu, the control panel and `gustav-tap status` show which step it is at and for how long:

| Step | What to expect |
|---|---|
| Rent a GPU | Usually seconds |
| Wait for the machine to boot | Usually a minute or two. If it never answers, it is turned off for you |
| Install ComfyUI on it | Usually the longest step: several GB. The amount on the machine's disk goes up while it works |
| Finish downloading models | Only if you chose models to preload |
| Start ComfyUI and connect | Usually under a minute |

- You can close the page meanwhile. Your server does the work.
- Wait until the power button marked **GPU** in ComfyUI turns green before you press Run. Until then, Run uses your server's own processor, which is very slow.
- The GPU is billed from the moment it is rented, so also during the setup.
- The machine reports every 10 seconds while it installs. If it goes quiet for more than a minute, the page says so. Only then might it
  really be stuck.

### Which GPU?

The menu looks at the workflow you have open and shows how big its models are, about how long they take to download, and which models have
no download link. By default they are downloaded while the GPU is being set up; untick the box if you do not want that.

- **It recommends a GPU** (★): the cheapest on which every step of the workflow fits in the GPU's own memory. Otherwise part of a model spills over
  into the machine's normal memory, which works but is much slower. If a bigger one can hold all models at once, that is shown too.
- **Auto: best value** rents the cheapest GPU that suits the workflow, so not always the cheapest in the list: one that would be slow for it, or where
  setting up was slow last time, comes last. It never goes over your price limit.
- A GPU that is **too small** shows about how much would spill over. One marked **disk too small** has no room for the models. GPUs like the
  V100 are marked **old** for newer kinds of models, which they run slowly.
- All this is estimated from the file sizes, plus 2 GB of working room for images and 8 GB for video. Very large images, batches and long clips need
  more. Models without a download link are not counted.
- The **Auto** choices follow the same idea: least spill-over first, then a place where setting up was not slow, then the lowest price,
  always within `MAX_PRICE_PER_HOUR`. The menu and the question before renting show which one it will be.

**Slow places.** Some machines download very slowly, whatever their GPU, and then setting up can take an hour. So a new machine's
download speed is checked for a few seconds before anything is installed:

- If you chose **Auto**, a crawling machine is ended and one somewhere else is rented instead, once. That one can cost more, within your limit.
- If you picked the GPU yourself, it is kept. You are told, and get a button to switch to a GPU somewhere else. The same button appears if
  the downloads slow down later. The other GPU must be free at the price shown before yours is ended.
- The list shows how it went last time, for example "ready in 3 min last time". `MIN_DOWNLOAD_MBS` and `SLOW_PLACE_DAYS` in `config.env` change
  the limits.

### Good to know

**Models live on the GPU machine only.** While the GPU is off, ComfyUI therefore shows every model as missing. That is expected. Each
new machine downloads what it needs again, unless you resume:

**Resume from a saved disk.** CloudRift usually keeps a machine's disk for a while after you turn it off, at no charge, and a new
machine can start from it. ComfyUI and the models are then already there. Such disks are at the top of the GPU list as
"Resume: ...". Treat it as a bonus: a session that was on for less than about 10 minutes usually leaves no disk.
One that is listed is kept for about 10 minutes, and after that until CloudRift needs the space. It also only works while that same
machine is free. If the disk is gone or the machine is taken, nothing is rented and you can start
normally.

**Custom nodes:** install them with the Manager, or list them in `comfy/custom-nodes.txt`. Nodes that need CUDA to install go in
`worker/worker-nodes.txt`. Two popular packs (VideoHelperSuite and KJNodes) are fetched from GitHub on the first start; remove them
from the list if you do not want them.

**Gated models:** add a Hugging Face or Civitai token under **Settings** in the control panel.

**Settings** are in `config.env`, with an explanation of each. Run `./setup.sh` after a change.

### From your own computer (optional)

`client/gustav-tap` (called `comfy-tap` before December 16, 2026) is a command-line remote for macOS and Linux (Python 3, nothing to install):

```bash
client/gustav-tap login https://YOUR-SERVER:8190
client/gustav-tap on
client/gustav-tap floor 2.50      # the low-balance cutoff
```

On a Mac, `client/install-mac.sh user@YOUR-SERVER` also copies finished results to `~/ComfyUI Exports` every minute and shows the
alerts as notifications.

## Security

- **Use it on a private network or VPN only. Do not open its ports to the internet.** Traffic is encrypted,
  but that does not keep strangers out: ComfyUI has no login (below).
- **The password protects everything that spends money**: turning the GPU on, choosing it, holding it, changing the cutoff and the
  settings. It also hides the balance and the log.
- **ComfyUI itself has no login.** Anyone who can reach port 8188 can see and change workflows and, *while the GPU is on*, run
  jobs on it, which also keeps the idle guard from ending the session.
- Custom nodes are code that runs on your server and on the GPU machine. Install only ones you trust.
- The GPU machine opens no ports for ComfyUI; everything goes through one SSH connection. Every rental is a new machine, so its SSH
  key is accepted on the first connection and checked after that.
- Your CloudRift key stays on the server. Hugging Face and Civitai tokens, if you add them, are copied to the rented machine, and
  removed from its disk when you turn it off, if it can still be reached. CloudRift may keep the rest of that disk for a while. You can
  delete it under Volumes in their console.

## If something goes wrong

- **No power button in ComfyUI**: in a narrow window the toolbar cuts it off. Widen the window, or open the menu at the top left and
  choose Extensions > GPU worker.
- **"host not allowed"**: you opened the panel under a name it does not know. Add the name to `ALLOWED_HOSTS` in `config.env`.
- **The GPU never becomes reachable**: it is terminated and that GPU and place are marked "failed" in the list. Pick another. Some
  home routers also block repeated SSH connections; look for a block in the router's security log.
- **"refused the controller's key"**: the machine probably needs its own public address. Check that `PUBLIC_IP=auto`.
- **Nothing runs after a server reboot**, and Docker reports "cannot assign requested address": Docker started before the network had
  its address. Run `docker compose up -d --force-recreate`. To prevent it, set `net.ipv4.ip_nonlocal_bind = 1` in
  `/etc/sysctl.d/`.
- **Logs**: in the control panel, or `docker compose logs`.

## Update or remove

Turn the GPU off first. Then, to update:

```bash
curl -fsSL https://comfyontap.com/install.sh | bash
```

Your settings, keys, workflows and images stay. If you used `git clone`, `git pull && ./setup.sh` does the same.

To remove it, **check in the CloudRift console that no instance is running**, because the guards stop with the containers:

```bash
docker compose down
```

Your workflows, results and keys stay in `data/` until you delete it. In the CloudRift console, delete the SSH key
`comfy-on-tap-controller`, which the first rental adds to your account, and revoke the API key you made for this.

## Development

The controller uses only Python's standard library. The tests use stand-ins for CloudRift and for a made-up second provider, and
rent nothing:

```bash
python3 -m unittest discover tests
```

| Path | What it is |
|---|---|
| `controller/` | Rents and sets up the GPU, holds the tunnel, runs the guards, serves the control panel |
| `proxy/` | The web server (Caddy) in front of both pages: https, and http addresses sent on to it |
| `controller/providers/` | Everything that knows about the company that rents out the GPU |
| `custom_nodes/comfy-on-tap/` | The power button in ComfyUI |
| `custom_nodes/comfy-on-tap-bridge/` | Sends Run to the GPU and brings the results back |
| `comfy/` | The server's ComfyUI image and its custom nodes |
| `worker/` | The setup script that runs on the GPU machine |
| `client/` | Optional tools for your own computer |

### Adding another GPU provider

CloudRift is the only provider so far, but the rest of the code does not depend on it. To add one:

1. Read `controller/providers/__init__.py`. It says what a provider must do, and the rules that protect people's money.
2. Write `controller/providers/NAME.py`, with `cloudrift.py` as the example.
3. Add it to `PROVIDERS` in `tests/test_providers.py`, with a stand-in for its API. That checks the promises every provider must keep.
4. Set `PROVIDER=NAME` in `config.env` and try it with a small balance.

`worker/bootstrap.sh` expects a full Ubuntu machine with `sudo` and systemd. A company that rents out containers also needs changes there.

## License

Copyright (C) 2026 thebattlewithin. [GNU AGPL, version 3](LICENSE) (AGPL-3.0-only). In short: you may use, change and share it, also
commercially. If you pass on a changed version, or let others use one over a network, you must offer them its source code under the
same license. It comes without any warranty. (The versions published on December 12, 2026 up to commit `8a3259b` were under the MIT
license.)

ComfyUI and the custom nodes are downloaded during installation and have their own licenses. This project is not affiliated with
Comfy Org or CloudRift.

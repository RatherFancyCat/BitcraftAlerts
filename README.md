# BitCraft Alerts

A small always-on-top desktop window for [BitCraft Online](https://bitcraftonline.com/) that watches your characters and warns you, with Windows notifications and an optional window flash, when something needs your attention.

<p align="center"><img src="icon.png" width="96" alt="BitCraft Alerts icon"></p>

## What it does

**Shows, for each character:**

- HP, stamina and food bars
- What you're doing right now, with the job's progress (gathering, building, terraforming, crafting)
- Station crafts and passive crafts, grouped by station, with progress and time left
- Active modifiers: buffs in green, debuffs in red
- The most recent alerts

**Alerts you when:**

- **You're in danger:** you've lost a set % of your HP (30% by default)
- Stamina or food falls to or below the %s you choose
- Your character stops working
- A station craft finishes, or all your passive crafts in a building are done
- The job you're working on is finished: resource used up, building built, terraforming done

**Optional window flash** (off by default):

| Alert | Flash |
|---|---|
| HP danger | Red, pulsing fast until your HP recovers |
| Stamina | Yellow, pulsing slowly |
| Job, station craft or passive craft done | Green fade with a ✔ |

Click a flash to dismiss it. Settings has a **Test flash** button.

You can track several characters at once. Every alert starts with the name of the character it's about.

## Using it

- **Move the window:** drag it anywhere.
- **Resize it:** drag the ◢ corner.
- **Always on top:** toggle the pin at the top.
- **Settings:** click ⚙, or right-click the window and choose **Settings**. Settings is where you enter your character names and choose the alert levels.

## Running it

### The .exe

Download `BitCraftAlerts.exe` from Releases and run it. Settings are saved in `%APPDATA%\BitCraftAlerts`.

The .exe isn't code-signed yet, so Windows SmartScreen may warn you the first time you run it. To run it anyway, choose **More info → Run anyway**.

### From source

You need Windows and Python 3.11 or newer.

```powershell
pip install websocket-client
python bitcraft_alerts.py
```

Settings are saved in `config.toml` next to the script.

To run the built-in checks:

```powershell
python bitcraft_alerts.py --selftest
```

### Building the .exe

```powershell
pip install pyinstaller
pyinstaller --onefile --windowed --name BitCraftAlerts --icon icon.ico --add-data "icon.ico;." --runtime-tmpdir "%LOCALAPPDATA%\BitCraftAlerts\runtime" bitcraft_alerts.py
```

The program is written to `dist\BitCraftAlerts.exe`.

## How it works

BitCraft runs on [SpacetimeDB](https://spacetimedb.com/). This tool reads your characters' public game state through the community read-only relay at `relay.bitcraftsync.app`, using live subscriptions, so nothing is polled. It looks up character names once through the [bitjita.com](https://bitjita.com/) API.

It only reads data. It never logs into your account, touches the game client, or sends anything to the game.

## Disclaimer

This is a fan-made tool. It isn't affiliated with or endorsed by Clockwork Labs. It depends on community-run services that may change or go offline.

## License

[MIT](LICENSE)

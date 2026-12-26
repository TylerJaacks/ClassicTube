# ClassicTube

ClassicTube brings back the built-in YouTube app on old iPhones, iPod touches and iPads. It has two parts:

- **`server/`**: a small Python server that speaks the old YouTube GData v2 API the app was written for. It answers each request using today's YouTube and sends back the XML the app expects. Video streams, thumbnails, search suggestions and captions are proxied through it.
- **`tweak/`**: a MobileSubstrate tweak for the stock YouTube app (`com.apple.youtube`). It sends the app's requests to your server instead of `gdata.youtube.com` and `www.google.com`, and skips the Apple device check that can no longer pass. You set the server address in **Settings > ClassicTube**.

It works like [TubeRepair](https://github.com/bag-xml/TubeRepair), but the server is self-hosted, and it aims to cover everything the app could do originally.

## What works

| In the app | What the server does |
|---|---|
| Featured | A mix of today's most-watched videos and the Music, News and Sports channels. With `--api-key` it uses YouTube's real "most popular" chart. |
| Most Viewed (Today, This Week, All) | The most-viewed videos uploaded in that period |
| Top Rated (Today, This Week, All) | Popular videos from that period, ranked by likes per view |
| Most Recent | The newest uploads |
| Search, with suggestions as you type | YouTube search, paged 25 at a time, with Google's suggestion service |
| Video details: views, likes and dislikes, date, description, category, tags | Read from the video page. With `--ryd`, dislike estimates come from Return YouTube Dislike. |
| Related videos, More From (the uploader's videos) | The "up next" list and the channel's uploads, paged |
| Comments: reading and posting | YouTube's comments. Comments posted from the app are kept on the server and shown first; they don't reach YouTube. |
| Playback on Wi-Fi and cellular | 360p H.264 MP4 (YouTube format 18), proxied with byte-range support. With `--hd`, 720p through HLS. |
| Sign in | Local accounts on the server, or a Google account linked through OAuth (see below) |
| Favorites, Playlists, Subscriptions, My Videos, Rate | Stored on the server for local accounts. A linked Google account uses its real YouTube data. |
| Flag | Written to the server log only, never sent to YouTube. |
| New videos from subscriptions | The newest 100 uploads across your subscriptions, refreshed every 10 minutes. |
| Bookmarks, History, Share | Built into the app; they work as before. History stays on the device: Google's API no longer gives access to an account's watch history. |

## Running the server

You need Python 3.10 or newer and [Node.js](https://nodejs.org) 22 or newer. yt-dlp uses Node to read YouTube's player code. Without it, or with an older version, videos won't play. Or run the server with Docker: see [Running with Docker](#running-with-docker).

```bash
cd server
```

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

```bash
.venv/bin/python -m classictube --port 8080
```

At startup the server prints the address devices should use, such as `192.168.1.20:8080`. It must be on the same network as the device, or reachable from it. You can check it from the device by opening `http://192.168.1.20:8080/` in Mobile Safari.

Keep yt-dlp up to date (`.venv/bin/pip install -U yt-dlp`): when YouTube changes its player, old versions stop finding video streams.

### Running with Docker

The image in `server/Dockerfile` includes Python, Node.js and yt-dlp. Every push to `main` that changes the server publishes it as `ghcr.io/tylerjaacks/classictube:latest` (for Intel and ARM computers) with the workflow in `.github/workflows/build-server.yml`. To use that image, put its name in place of `classictube` at the end of the `docker run` command below and skip the build.

To build it yourself, from the repository folder:

```bash
docker build -t classictube server
```

Then run it. Accounts live in the `classictube-data` volume, and the settings come from your `classictube.env` (leave out `--env-file` if you have none):

```bash
docker run -d --name classictube -p 8080:8080 -v classictube-data:/data --env-file server/classictube.env --restart unless-stopped classictube
```

Devices use your computer's network address and the published port, for example `192.168.1.20:8080`. Add options at the end of the `docker run` command, for example `--region GB`. For 720p, build with `--build-arg WITH_FFMPEG=1` and add `--hd`.

To update yt-dlp, rebuild without Docker's cache and start a new container. The volume keeps the accounts:

```bash
docker build --pull --no-cache -t classictube server
```

```bash
docker rm -f classictube
```

Then run the `docker run` command above again.

### Options

| Option (environment variable) | Default | What it does |
|---|---|---|
| `--host` (`CLASSICTUBE_HOST`) | `0.0.0.0` | Address to listen on |
| `--port` (`CLASSICTUBE_PORT`) | `8080` | Port to listen on |
| `--public-url` (`CLASSICTUBE_PUBLIC_URL`) | the request's Host | `http://host:port` the devices use, if it differs (for example behind a reverse proxy) |
| `--data-dir` (`CLASSICTUBE_DATA`) | `data` | Where `accounts.json` (accounts, favorites, playlists, subscriptions, comments) is kept |
| `--region` (`CLASSICTUBE_REGION`) | `US` | Country used for charts |
| `--language` (`CLASSICTUBE_LANGUAGE`) | `en` | Language for titles and dates |
| `--api-key` (`YOUTUBE_API_KEY`) | none | Optional YouTube Data API v3 key: the real "most popular" chart for Featured, and faster video details |
| `--oauth-client-id`, `--oauth-client-secret` (`GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`) | none | Optional: lets users link their Google account (see below) |
| `--closed-registration` | off | Don't create a local account when an unknown user signs in |
| `--hd` (`CLASSICTUBE_HD=1`) | off | Offer 720p to devices that can play it. Needs ffmpeg; see below. |
| `--ffmpeg` (`FFMPEG`) | found on `PATH` | Path to ffmpeg |
| `--node` (`NODE`) | found on `PATH` | Path to node |
| `--cookies` (`CLASSICTUBE_COOKIES`) | none | A Netscape `cookies.txt` passed to yt-dlp, for age-restricted videos |
| `--ryd` (`CLASSICTUBE_RYD=1`) | off | Show dislike estimates from returnyoutubedislikeapi.com |
| `--log-level` (`CLASSICTUBE_LOG`) | `INFO` | `DEBUG` logs every upstream call |
| `--env-file` | `classictube.env`, if present | A file of `KEY=VALUE` lines for the environment variables above, read at startup. Variables already set in the environment win. `classictube.env.example` lists them all. |

### Accounts and signing in

The app signs in with Google's old ClientLogin service, which shut down long ago. **With ClassicTube the username and password typed in the app go to your ClassicTube server, not to Google.** The server never needs or sees a Google password. Don't reuse a password you use elsewhere.

- **Local accounts (default):** the first time someone signs in with a new username, the server creates an account with that password. After that the password must match. Passwords are stored as salted PBKDF2 hashes in `accounts.json`. Favorites, playlists, subscriptions, ratings and comments of local accounts live on the server. Use `--closed-registration` to stop new accounts from being created.
- **Linking a Google account (optional):** see [Signing in with a Google account](#signing-in-with-a-google-account). After linking, Favorites, Playlists, Subscriptions, My Videos and ratings use the person's real YouTube account. Favorites are the channel's Liked videos, since Google retired the old Favorites list: adding a favorite likes the video and removing one removes the like. If the channel has a playlist called Favorites, as many older accounts do, that playlist is used instead. Comments they post stay on your server, because Google doesn't allow this kind of sign-in to post comments.

### Signing in with a Google account

The server links Google accounts with Google's sign-in for TVs and other limited-input devices. Nobody types a Google password into the app or the server: the person approves access on google.com in any browser.

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project.
2. Under **APIs & Services > Library**, enable **YouTube Data API v3**.
3. Under **Google Auth Platform**, set up the consent screen and choose **External**. Then, under **Audience**, click **Publish app** so the status is **In production**. You can instead leave it in **Testing** and add test users, but then each link lasts only 7 days, and Google refuses some accounts as test users.
4. Under **Clients**, create a client of type **TVs and Limited Input devices**. Note its client ID and client secret.
5. Optional: under **APIs & Services > Credentials**, create an API key and restrict it to YouTube Data API v3.
6. Copy `server/classictube.env.example` to `server/classictube.env` and fill in the values. The server reads this file at startup. Keep it private, for example with `chmod 600 classictube.env`:

   ```
   GOOGLE_OAUTH_CLIENT_ID=1234-abcd.apps.googleusercontent.com
   GOOGLE_OAUTH_CLIENT_SECRET=GOCSPX-...
   YOUTUBE_API_KEY=AIza...
   ```

   Use `--env-file PATH` to read a file from somewhere else.
7. Restart the server.

To sign in, open Favorites or My Videos on the device and sign in with a new username and a password. These are the ClassicTube login for this account, not the Google account's. The app shows "YouTube Sign In Required" and opens a page on your server in Safari. Choose **Link my YouTube account**. The page shows a code: enter it at google.com/device on any phone or computer and approve access. When Google asks which account to use, choose the one with your YouTube channel. If your channel is a brand account, Google lists it separately, with "YouTube" after its name; your plain Google account may have no channel of its own, and the server will ask you to link again. When the Safari page says the account is linked, go back to YouTube and sign in again with the same username and password.

When the project is **In production**, Google shows a "Google hasn't verified this app" warning during sign-in: choose **Advanced**, then **Go to** your app. Verification isn't needed for personal use. While the project is in **Testing**, only its test users can sign in, and each link lasts 7 days.

The link asks for the `youtube` permission, the broadest one Google allows for this kind of sign-in. It covers playlists, subscriptions, ratings and reading the account's videos, but not posting comments.

### 720p (`--hd`)

YouTube no longer offers 720p as a single MP4 file. With `--hd`, the server offers 720p to devices that ask for it (iPhone 4 and newer on Wi-Fi) and uses ffmpeg to repackage YouTube's 720p video and audio as HLS while the video plays. It only copies the streams and doesn't re-encode them. This needs `ffmpeg` installed (`brew install ffmpeg` on a Mac). **This path is untested**: it was written without ffmpeg available.

## Building and installing the tweak

Every push to GitHub builds the package with the workflow in `.github/workflows/build-tweak.yml`: download it from the run's **Artifacts**. A push to `main` also publishes a release with the package attached, named after the version in `tweak/control` (such as `v1.0.0`). Each version is released once: raise `Version:` to publish the next one.

To build it yourself, you need [Theos](https://theos.dev), the iOS 9.3 SDK and Xcode on a Mac. The tweak is built for armv7.

1. Install Theos with the iPhoneOS9.3.sdk in `$THEOS/sdks`.
2. Make a patched copy of the SDK for this project (once):

   ```bash
   cd tweak
   ```

   ```bash
   ./tools/setup-sdk.sh
   ```

   This copies the SDK into `tweak/.sdk/`. It removes the Intel architectures from its `.tbd` stubs and adds the memory functions old devices export, so current Xcode linkers accept it.
3. Build the package:

   ```bash
   make package FINALPACKAGE=1
   ```

   The package lands in `tweak/packages/com.classictube.tweak_1.0.0_iphoneos-arm.deb`. It uses gzip compression, which old versions of dpkg can read.
4. Install it on the device. It needs **MobileSubstrate** and **PreferenceLoader**. Served from a Cydia repository, Cydia installs them too. To install the file directly with `dpkg -i` as root, install both from Cydia first.
5. Open **Settings > ClassicTube** and type the server address, for example `192.168.1.20:8080`. Then quit YouTube from the multitasking bar, or reboot, and open it again. The app reads the server address only once per launch. Without PreferenceLoader, set the address in `/var/mobile/Library/Preferences/com.classictube.prefs.plist` instead: a `Server` string and an `Enabled` boolean.

### Which devices

- **Tested:** iPhone 4 on iOS 5.1.1.
- **Expected to work, untested:** other devices with an armv7 processor on iOS 3.1 to 5.1.1. That means iPhone 3GS, iPod touch 3rd generation (32 and 64 GB) and 4th generation, and the original iPad. Reports from these devices are welcome.
- **Not supported:** the original iPhone, iPhone 3G and the first two iPod touch models (armv6). Current compilers can't build armv6 code.
- **iOS 6:** Apple removed the YouTube app in iOS 6, so there's no stock app for the tweak to fix. Google's own YouTube app for iOS 6 uses a different API and isn't covered.
- **iPhone 3GS and iPod touch 3rd generation:** YouTube's 360p MP4 is H.264 Baseline for some videos and Main profile for others. These devices officially play only Baseline, so some videos may not play on them. The iPhone 4 and later play both.

## How it works

The YouTube app gets its server from the `ServiceHost` preference (domain `com.apple.youtubeframework`) and builds every API URL from it. The tweak hooks `CFPreferencesCopyAppValue` to return your server for `ServiceHost`, `SuggestionsURL` and `CategoriesURL`. It also hooks `NSURL` creation to redirect the few hard-coded `https://www.google.com/youtube/…` (sign-in) and `gdata.youtube.com` URLs to plain `http://` on your server. iOS 3 to 5 can't connect to today's HTTPS servers, so everything runs over HTTP on your network.

The app used to authenticate itself to YouTube with a device certificate that Apple's servers no longer accept. The tweak marks that device authentication as done and gives the app a placeholder token, so requests go straight out.

On the server, each GData request is answered from YouTube's InnerTube API (the one youtube.com uses) and, optionally, the Data API v3. Video URLs in feeds point back at the server: `/videoplayback/VIDEO/FORMAT.mp4`. The server resolves the real stream with yt-dlp when it's played and proxies it with byte-range support.

## Troubleshooting

- **"Cannot connect to YouTube":** open `http://SERVER:PORT/` in Mobile Safari on the device. If that fails, the device can't reach the server: check the address, the port and the Mac's firewall.
- **The app still uses the old server after you change it:** quit YouTube fully and open it again.
- **A video won't play:** look at the server log. Usually yt-dlp couldn't get a stream; update it with `pip install -U yt-dlp` (with Docker, rebuild the image), and check that Node.js 22 or newer is found: the server warns at startup if it isn't. Some videos (live streams, paid films and TV episodes, members-only videos) have no stream the app can play, and are marked as unavailable.
- **Sign-in fails with "incorrect username or password":** the username exists on the server with a different password. Accounts are in `DATA_DIR/accounts.json`.

## License

ClassicTube is free software under the [GNU General Public License, version 3](LICENSE). You may use, change and share it; if you share a changed version, it must stay under the same license, with its source code available.

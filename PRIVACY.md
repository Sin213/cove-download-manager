# Privacy Policy - Cove Download Manager (browser extension)

_Last updated: 2026-11-15_

Cove Download Manager is a browser extension that hands downloads off to the
Cove Download Manager desktop application running on the same computer. This
policy describes what the extension looks at, what it keeps, what it passes to
the desktop app, and what leaves your computer as a result.

It covers both the Chrome and the Firefox builds. They are built from one
source tree and differ in which modules each one ships; where that changes what
happens, it is called out.

## Summary

- The extension has no server of its own, sends nothing to the developer, and
  contains no analytics or tracking code.
- It does inspect pages you visit, locally, to find video and audio you could
  download. That is local processing, and it is disclosed here because it is
  still handling of your data.
- When you start a download, the extension passes the download address, a
  filename, and the referring page address to the local Cove desktop app. The
  extension reads and forwards only the Firefox Gofile accountToken described
  below; other handoffs do not read or send browser cookies. Extension builds
  that are still installed from before this change did, and keep doing so until
  they are updated. On Firefox it also passes your browser's user-agent
  string when you grant the optional technical-data permission, and omits it
  when you do not. On Chrome the user-agent is always included.
- A download that the browser reports as private or incognito is left to the
  browser and is not handed to Cove; see Private and incognito windows below.
- Cove then contacts the site you chose in order to download the file. The
  Firefox Gofile relay keeps its accountToken in memory and sends it only to
  Gofile for that transfer, never to aria2. For other new downloads, Cove
  discards the legacy cookie values it receives before it creates the
  download, so they are not kept in the new download's record or database entry,
  and Cove does not pass them to its download engines; a file that needs your
  browser login may therefore not download in Cove. Apart from the Firefox
  Gofile accountToken, an updated extension does not send cookie values.
  An updated Cove desktop app discards any legacy values that an older
  extension still sends; older installed Cove builds are not assumed to do so,
  and downloads added by
  earlier versions of Cove may have stored cookies on your computer, which Cove attempts to clear when it starts and no longer restores into download tasks (see Cookies below). The download
  itself is a normal network request to that site.
  "Local handoff" describes how Cove is reached, not the download.
- On Chrome, for a Buzzheavier download, the extension itself makes one request
  before handing the download to Cove: a first-byte check of the download
  address, sent without cookies or any sign-in. See "Buzzheavier downloads
  (Chrome)" below.
- Settings and a bounded diagnostics log are stored in your browser's local
  storage on your device.

## What the extension looks at, and when

### Pages you visit

On every ordinary web page (`http` and `https`, including frames), a content
script looks for `<video>` elements. Finding them means walking the page's
elements, including into open shadow roots, and watching for elements added
later. It reads:

- the element's own media address (`currentSrc`, `src`, or a child `<source>`),
  and whether it has buffered enough to be playable,
- the element's position and size on screen, and the page's scroll position, so
  the Cove button can be drawn over the player,
- the page address.

On Firefox only, it additionally looks at the video's ancestor elements for the
nearest one carrying a `data-hls-url` attribute, and reads that attribute's
value. Some players publish a stream address there for a video that has no
plain file address of its own, and that is the address Cove would be given.
The Chrome bundle does not ship this and never reads it.

No other attribute, no page text, and no form field is read.

This runs locally in the page. Nothing is sent anywhere because of it, and
nothing is stored. It exists so the Cove button can appear over a video rather
than on every page.

The button appears while a video is playing, before its address has
necessarily been resolved. If pressing it turns out to find no downloadable
address, it says so and sends nothing.

`<audio>` elements are not looked for and are not scanned. Audio is reachable
only by right-clicking a player yourself, which reads nothing from the page
until you do.

If you then press that button, the tab's title is used to suggest a filename,
and the media address and page address are handed off as described below.

It is not a scan of page text, form fields, or credentials, and the extension
does not build a history of the pages you visit.

On Firefox only, the extension additionally watches response headers for HLS
playlists so that streamed video can be listed in the popup. Chrome does not
ship that code and does not request the `webRequest` permission at all.

### Downloads you start

When the browser begins a download, the extension reads the browser's own
record of it: the address, the suggested filename, the referring page address,
and the size. It acts on it only when interception is enabled, the address is
not on a domain you excluded, and the file type is one you allowed.

Your minimum size applies when the browser gives a usable positive size at the
moment the download starts. When the browser reports the size as unknown, the
minimum cannot be applied, and Cove may take over a download that later turns
out to be smaller than that minimum.

Whether a size is available at that moment is the browser's decision, not the
server's. A server declaring a `Content-Length` does not guarantee that the
browser exposes that length when the download starts. In the Firefox version
and fixtures tested for this release, the size was reported as unknown at that
moment for every download, including one whose server did declare a length, so
the minimum did not apply to any of them. This is a limit of what the browser
reports, and it may differ on other versions.

### Buzzheavier downloads (Chrome)

When you click Download File on a Buzzheavier page, Chrome starts a download
from a Buzzheavier delivery address of the form
`https://<name>.buzzheavier.com/d/<identifier>?v=<token>`. The extension treats
an address as a Buzzheavier download only when it has exactly that shape. A
Buzzheavier page address, a look-alike domain, and an address with a username,
password, port, extra path or extra query parts are not treated this way.

Before it asks Cove to take that download over, the extension sends one request
of its own to that same address: a GET for the first byte (`Range: bytes=0-0`).
The request carries no cookies, no Authorization header and no referrer, does
not follow redirects, and is given up after 10 seconds. The extension reads only
the response status and headers (content type, size and the suggested filename)
to confirm that the address is a real file rather than a web page or an error,
that its size matches what Chrome reported, and to learn the filename. The
response body is discarded. The address contains a token that Buzzheavier issued
for your download; the extension does not write the address or the token to the
console, the diagnostics log or notifications.

If the check fails, or Cove is closed, refuses, or does not answer within 30
seconds, nothing is handed to Cove and Chrome's own download continues as
normal. Chrome's copy is cancelled only after Cove accepts the download. The
request goes only to Buzzheavier, the site you are already downloading from. No
Buzzheavier account or API key is used. Firefox does not do this.

### Right-click downloads

Choosing "Download with Cove" gives the extension the address of the link,
image, or media element you clicked, the address of the page it is on, and the
page title, which is used to suggest a filename.

On Chrome, a media address whose path ends in `.m3u8`, `.m3u`, or `.mpd` is
refused at this point and nothing is handed off. The same refusal now also
applies to the Cove button described above, so both ways of handing a media
address to Cove on Chrome are held to it.

That refusal is narrow. It reads the address path and nothing else, so it
catches only an address that names one of those three suffixes. It is not a
general block on any category of site, and it is not a check that an address is
a direct media file: a playlist served without one of those suffixes is not
recognised, and where an address redirects is not inspected. Refusal means
nothing is handed off and no alternative address is substituted; the request
simply ends. Ordinary link and image downloads, and downloads the browser
itself starts, do not go through this refusal at all.

Firefox ships no such refusal, and its right-click and Cove button behaviour is
unchanged.

### Cookies

For a Gofile download in Firefox, the extension reads the Gofile `accountToken`
cookie from the specific browser download request to a Gofile storage server
(`store*.gofile.io`). It forwards only that one value to the Cove app running on
this computer for that download. Other cookies and the complete Cookie header
are not forwarded. No Gofile API key or Premium account is needed.

The extension holds this value only in memory, for at most ten seconds before
handoff, and consumes it once. Cove keeps it in memory for the transfer. It is
not written to disk or logs, is not sent to aria2 or any host other than Gofile,
and after a Cove restart a fresh download from Firefox is needed. A missing,
expired or ambiguous session leaves the download in Firefox. Firefox is only
cancelled after Cove positively confirms the relay handoff.

Other download routes do not read browser cookies. Extension builds from before
the cookie-removal change passed all cookies for a download address over the
local handoff. An updated Cove desktop app discards any legacy cookie value that an
older extension build still sends: it is not kept in the download's record or
database entry, is not forwarded to Cove's download queue and is not passed to
its download engines. Older installed Cove builds are not assumed to have this
protection. An older extension build still passes the cookie values through the
browser's native messaging channel to Cove's native helper before an updated
Cove discards them.

Downloads added by earlier versions of Cove may have stored their cookies in Cove's local database on your computer. When it starts, Cove attempts to clear those stored cookie values from the cookie field of the download records in the database that this copy of Cove uses, checks the result with a separate query, and tries again the next time it starts if the attempt is incomplete or cannot be confirmed. After a confirmed success the cookie field of those records no longer holds cookie values. This clears the cookie field only: other fields of the same records, including saved error messages, are not changed by this cleanup, and the databases of other Cove installations or portable copies are not touched. Cove does not erase the database file, so old copies can remain in leftover parts of that file, in backups, in file system snapshots and in other historical files, and Cove makes no promise that they are erased. Cove no longer restores stored values into download tasks, so they are not forwarded to download engines through the normal restored-download path, and older downloads that relied on them may fail. Cove normally clears the stored values before it reads the download records at start-up, but if the attempt is incomplete the values can still be briefly loaded into memory. An older extension build that has not been updated still passes cookie values from the browser to Cove's native helper. An updated Cove desktop app discards them; older installed Cove builds are not assumed to. This change does not remove all cookie exposure.

Apart from the Gofile accountToken described above, this version of the extension
does not read or store browser cookie values.

### Private and incognito windows

The extension does not hand a download to Cove when the browser reports it as
private (Firefox) or incognito (Chrome). It relies on the browser's own report
of whether a download is private. If the browser reports that a download is
private, or does not say, the extension leaves the download to the browser: it
does not send its address to Cove, does not cancel it, does not erase it from
the browser's list and does not start a copy of it. The in-page button is not
offered in tabs the browser reports as private, and the right-click entry and
the Firefox popup's stream button send nothing from them.

Whether the extension runs in private windows at all is your browser's setting
(Firefox: Run in Private Windows; Chrome: Allow in Incognito). Extension builds
from before this change do not apply this rule and can still hand over private
downloads that the browser shows them, and this change does not remove anything
such a build already handed to Cove. This covers what the extension hands to
Cove. It does not hide private browsing from your browser, from websites or from
other extensions, and a download you add in the Cove app yourself is not
affected.

## What is passed to the Cove desktop app

Handoffs travel over the browser's native messaging channel to Cove on the same
computer. A handoff carries:

- the download address,
- a filename, derived from the browser's suggestion, the address, or the page
  title,
- the referring page address,
- your browser's user-agent string - on Firefox only while you grant the
  optional technical-data permission, and always on Chrome,
- the file size where the browser knew it,
- an opaque request id used to match up log entries.

The Firefox Gofile relay sends exactly the action `download_gofile_relay`, the
download address, the filename and the captured `accountToken` value as
`gofileToken`. It sends no other cookies, Cookie header, referrer, user-agent or
file size. The value goes only to the Cove app on this computer for that download.

Not every route sends every field. A right-click handoff sends no size. The
Firefox stream handoff sends no referrer or browser cookie
values. Earlier builds included an empty `cookies` field
in this handoff; the updated extension omits that field.
Nothing else about the
page, and no page content, is included.

The popup additionally asks Cove for its version and for the list of downloads
currently running, so it can show connection status and progress.

## What leaves your computer

Reaching Cove is local. The download is not.

To perform the download, Cove's download engine requests the file from the site
the address points at. For the Firefox Gofile relay, Cove sends the captured
accountToken only to Gofile over HTTPS for the transfer; it is never sent to
aria2 or another host. Other new downloads do not pass browser cookies to the
engine. Cove no longer restores cookies stored by earlier
versions into download tasks, so they are not forwarded to the download engine
through the normal restored-download path.

For streaming (HLS) downloads Cove sends only the referring
page's origin (scheme, host, and port) as the referrer when that page address is
valid, and otherwise omits the referrer. For downloads Cove performs with yt-dlp,
the referrer that Cove itself supplies is likewise limited to that origin, or
omitted. yt-dlp and its extractors may add their own referrer headers, and the
origin can be received by other servers the download engine contacts, for example
after a redirect. FFmpeg can still forward cookies issued by stream servers
across hosts; this is a known open limitation and does not provide complete
credential containment.

For new downloads, Cove stores only that origin as the referrer in the download record, not the full page address. Download records created by earlier versions of Cove can still contain the full page address that the browser reported, including its path and query string. This version does not rewrite those stored values; it reduces them to their origin before using or showing them. The stored text can remain in the database file, in backups and in file system snapshots.

If Cove cannot be reached on a right-click handoff, the extension falls back to
letting the browser download the file, which likewise contacts that site.

The one exception is the Chrome check for Buzzheavier downloads described under
"Buzzheavier downloads (Chrome)": the extension itself requests the first byte
of that download address from Buzzheavier, without cookies or any sign-in.

No other network activity originates from this extension. There is no
developer-controlled endpoint for it to contact.

### How Firefox categorises this

Firefox has a built-in data-collection consent model, and Mozilla treats data
passed to a native application through Native Messaging as declared data
transmission. The Firefox build therefore declares four **required**
categories:

- **Browsing activity**, which in Mozilla's definition is information about
  the websites you visit, such as specific URLs and domains. That is the
  address of the file being downloaded and the address of the page you started
  it from. This is not your browsing history: it is the one address you chose
  to download and the page you chose it from, at the moment you chose it.
- **Website content**, which in Mozilla's definition covers what is on a page
  and what is embedded in it, including cookies, page headers, and request and
  response information. That is the media address described above.
- **Website activity**, which covers actions such as saving and downloading.
  That is the handoff itself.
- **Authentication information** (`authenticationInfo`), because the Gofile
  relay passes the accountToken session value to the local Cove app.

These categories are required for the download handoffs described above.

One further category is declared as **optional**:

- **Technical and interaction data**, which in Mozilla's definition covers
  device and browser information. For this add-on it means one field and
  nothing else: the browser user-agent.

Cove may pass the browser user-agent to the locally installed Cove application
so downloads can use browser-compatible request headers. Firefox users may
decline or disable this optional technical-data permission, in the install
prompt or later in about:addons. When it is not granted, Cove does not
transmit the browser user-agent, and downloads continue to work.

The add-on checks your current choice before each handoff, so turning the
permission off takes effect on your next download rather than at the next
restart. It never asks for the permission in the middle of a download.

This optional permission covers the user-agent only. The addresses,
referrers, Gofile session value and download action are covered by the four required
categories above and remain necessary for the feature to work; declining the
technical-data permission does not change them.

The declaration does not describe anything beyond what this policy already
sets out. In particular it does not mean data is sent to the developer, that
analytics or tracking exist, that anything is sold or shared for advertising,
or that cookies are stored on a remote server. The recipient is the Cove
application on the same computer, and the only remote request is the one Cove
makes to the site being downloaded from.

Earlier versions of the Firefox add-on declared that no data was collected.
That was not accurate for an extension whose purpose is handing downloads to a
local application, and it was corrected in Firefox version 1.4.10. Firefox may
ask you to confirm the declared categories when the add-on updates.

## What is stored on your device

- **Settings** in local storage: interception on/off, minimum file size,
  intercepted file types, excluded domains, and whether the in-page button is
  shown. These never leave your device.
- **Diagnostics** in local storage: a rolling log of at most 300 recent events,
  kept so a support report can be produced after something goes wrong.
- **Short-lived working state**: the ids of downloads the extension cancelled
  after handing them to Cove, so they can be cleared from the browser's list,
  and a five-second record of recently handed-off addresses so the same
  download is not sent twice. On Firefox, playlist addresses seen in a tab are
  held while that tab is open, and dropped when it closes or when it navigates
  to a different address. Reloading the same address does not clear them, so
  addresses seen before a reload can still be listed after it.
- **Gofile session value**: the captured accountToken stays only in volatile
  extension memory for at most ten seconds before handoff, then only in Cove's
  memory for the transfer. It is not written to disk, logs, local storage or
  session storage. Restarting Cove requires a fresh Firefox download to
  capture a new value; no Gofile API key or Premium account is needed.
- **A pending site exclusion**, while one is waiting for your confirmation.
  Choosing "Exclude this site" from the in-page button's menu does not change
  any setting. It records one pending entry and opens a Cove confirmation page.
  The entry holds a randomly generated token, the hostname being confirmed,
  the time it was created, and the id of the tab the request came from. It
  holds no address, no page title, and no cookies.

  This entry lives in session storage, which the browser keeps in memory and
  does not write to disk, and which the extension does not expose to the
  scripts it runs inside web pages. It is discarded when the browser session
  ends.

  It stops being treated as valid two minutes after it is created. Removal is
  separate from that: the entry is deleted when you confirm it, when you cancel
  it, and otherwise the next time the extension reads or sweeps its pending
  entries after the two minutes have passed. Nothing deletes it on a timer at
  the two-minute mark, so an unconfirmed entry can still sit in memory,
  already refused as expired, until the extension next looks or the session
  ends.

  If you do confirm, the hostname is then added to **excluded domains** in the
  settings above, which is ordinary persistent local storage and stays until
  you remove it. Cancelling writes nothing at all.

### What the diagnostics log contains

Each entry holds a timestamp, a severity, the component that recorded it, an
event name, a random per-session id, and a small set of fields.

Addresses, page titles, filenames, cookies, referrers, user-agent strings, and
message payloads are removed by field name before an entry is written; they are
dropped, not shortened. Any address that still appears inside a remaining text
value is reduced to its scheme, host, and first path segment, with a deep
subdomain replaced by a placeholder. Long identifiers and UUIDs are replaced.
Your browser is recorded as a family and major version, such as "Firefox 140",
never the full user-agent string.

"Copy diagnostics" places that report on your clipboard when you press it, and
nowhere else. "Clear diagnostics" deletes the stored log. Nothing is sent
anywhere automatically.

If you send a diagnostics report to a maintainer, you are sharing it
deliberately, and what it contains is what is described above.

## Permissions and why they are requested

- `nativeMessaging` - to reach the Cove desktop app.
- `downloads` - to see downloads the browser starts, cancel one that Cove has
  accepted, and fall back to a browser download when Cove is unavailable.
  Downloads the browser reports as private are not handed to Cove.
- `contextMenus` - for the "Download with Cove" entry.
- `notifications` - to report that a handoff succeeded or failed.
- `storage` - for the settings and the diagnostics log described above.
- Access to all sites - because a download can start on any site, and the
  in-page button has to be able to appear on any site with a video.
- `webRequest` (Firefox only) - to notice HLS playlists in response headers and
  read the Cookie header of the specific Gofile download request, retaining
  only its accountToken value for the local relay handoff.

## Data sharing

Data is not sold, and is not transferred to any third party. It is not used for
anything unrelated to performing a download you asked for, and it is not used
for creditworthiness or lending purposes.

## Contact

Questions: open an issue at
https://github.com/Sin213/cove-download-manager/issues

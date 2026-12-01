# oTree Lab Launcher: user guide

## 1. Introduction

The oTree Lab Launcher takes a working oTree experiment and runs it in your lab in
a few clicks. You point it at your project folder; it sets up the database, the
per-seat participant links and the room, then starts the oTree server.

It runs as a desktop app that opens in your default browser (there is also a
simple native-window version, called Tk below). Two people use it: a **lab
manager** who sets each computer up once, and **experimenters** who then launch
their own studies.

For a three-page overview with pictures, see the quick guide
[Using_oTree_Lab_Launcher.pdf](Using_oTree_Lab_Launcher.pdf).

Latest information about the launcher: [juliantait.eu/otree-lab-launcher.html](https://juliantait.eu/otree-lab-launcher.html).

**Contents**

- [2. Lab manager: one-time setup](#2-lab-manager-one-time-setup)
- [3. Experimenter](#3-experimenter)
- [4. Screens](#4-screens)
- [Appendix: for script writers](#appendix-for-script-writers)

## 2. Lab manager: one-time setup

Once a computer is set up, experimenters only open the launcher, point it at
their project and launch.

### Your settings

Everything the launcher saves lives in the `data/` folder next to the app. An
update never touches it. Three files matter:

- **`lab_info.json`: the lab.** Labs, room maps, the default oTree admin login,
  the GitHub organisation and the other lab-wide choices. **Copy this one file to
  every computer of the lab.** It holds no database passwords.
- **`machine.json`: this computer only.** Which lab it is, its Postgres login and
  its databases with their passwords. Never copy it.
- **`saved_configs.json`: this computer's saved configs.**

The full list of files is in `app/assets/data_folder_README.md`. The room map
format is in `app/assets/maps/README.md`.

### The setup wizard (once per computer)

When a computer has no lab yet, the launcher opens a setup wizard:

1. **Lab.** Pick the lab from `lab_info.json`. On the very first computer, add
   it: **a name, the host address of the machine that runs sessions, its port and
   the seat list**, then **Next** (or **Use example values**). Leave the port at
   8000 unless your lab needs another. The default room, shortcut label, room map
   and default oTree admin login are under **More options**.
2. **Postgres on this computer.** The Postgres superuser (prefilled `postgres`)
   and its password, then **Next**, which tests the login. Leave the password
   blank if this Postgres user has none (Postgres.app on a Mac, a trust login).
   **No Postgres? Click Skip**: the wizard finishes and launches use oTree's own
   SQLite until you add a Postgres login in Settings.
3. **Databases.** Keep or change the prefilled name and click **Save**: the
   wizard creates the database with the login from step 2. Tick **Advanced** to
   give it its own user or to link a database that already exists. **+ Add
   another database** adds more; **Skip** sets the computer up with none.

**To set up the next computer of the same lab: copy `lab_info.json` into its
`data/` folder and start the launcher.**

Everything is editable later under the **gear (Settings)**: each section is one
line with an **Edit** button, and the **i** next to a title explains it.

### Databases

- **SQLite needs no setup.** It is the **"No lab database (oTree SQLite)"**
  option and always works.
- **Postgres** gives the computer a default database every experimenter gets in
  one click, and lets anyone create their own. Install PostgreSQL and enter the
  superuser login in the wizard or in Settings. Creating a database from the app
  also needs `psycopg2` (`pip install psycopg2-binary`).
- **Create a new database** asks for a name and the researcher. The database then
  uses this computer's Postgres admin login, so changing that login in Settings
  changes it for these databases too. **Tick Advanced and fill in User** to give a
  database its own role and password. On a standard Windows install, **set a
  password** for such a user.
- **In Settings -> Databases**, the round button makes a database this computer's
  default; **Edit** and **Delete** are on its row. Delete removes it from the
  launcher's list only, never from Postgres.
- **Databases stay on this computer by default** ("Databases on this computer
  only (localhost)", a lab setting). **To use a database on another computer,
  untick it, then in the add-database dialog click the pen at the end of the Host
  box** and type the address. Such a database can only be registered, not
  created, and is shown with its address in grey (*on 192.0.2.10:5432*). That
  computer's firewall and Postgres (`listen_addresses`, `pg_hba.conf`) must allow
  the connection: test it with `psql -h` first.
- A `localhost` database marked **"Created on <computer>, not this computer"**
  was made on another computer: the database of that name here is different data.

### GitHub

Optional. With it, experimenters get studies from the lab's GitHub organisation
onto the lab PCs and keep them up to date
([how](#bring-your-study-to-the-lab-with-github)). The organisation owns the
studies, so they outlive any one researcher, and lab PCs can read without being
able to push. Below, `<your-org>` is the organisation and `<lab-account>` the
lab's own GitHub account.

**On GitHub, once:**

1. **Create an organisation** (the free plan is enough):
   [GitHub: create an organisation](https://docs.github.com/en/organizations/collaborating-with-groups-in-organizations/creating-a-new-organization-from-scratch).
2. **Settings -> Member privileges: Base permissions = Read**, and under
   Repository creation **tick Private**. Members can then read every repo and
   create their own.
3. **Invite the researchers, and `<lab-account>`, as members.** No lab account
   yet? Sign one up with a lab email address.
4. **Settings -> Third-party Access -> Personal access tokens -> Settings: allow
   fine-grained tokens.** Optionally require owner approval.

**On each lab PC:**

1. **Gear -> Settings -> GitHub -> Edit. Type the organisation name.** It is
   saved in `lab_info.json`, so copying that file sets it on the other PCs.
2. **Click Add token, then Create the token on GitHub**, signed in as
   `<lab-account>`. GitHub's form opens filled in (the organisation, *Contents:
   Read-only*, an expiry). **Choose All repositories, generate, copy.** Keep the
   token with the lab's admin passwords; approve it if your organisation asks.
3. **Pick your name under Added by, paste the token, Save.** The launcher checks
   it with GitHub first and stores it in the computer's own credential store
   (Windows Credential Manager, macOS Keychain), never in its own files.

**Never put a personal account's login on a shared PC**: everyone using it would
act as that person on GitHub. On a researcher's own computer, a GitHub sign-in git
already has is used as it is.

- **Renew**: from 14 days before expiry the launcher warns at start. **On GitHub,
  Regenerate the token, then Add token on each PC and Delete the old one.**
- **Revoke** (a PC lost, a token leaked): **delete it on GitHub**, then make a new
  one.
- **Tick Allow experimenters to switch branches** in Settings -> GitHub to let
  them switch a study's branch.
- **Studies from `<your-org>` on this computer** in Settings -> GitHub lists who
  got which study.
- **Several tokens** on one PC are fine: getting a study uses the first that can
  open it.
- **Moving to another organisation**: transfer the repos on GitHub, make a new
  token for the new organisation, change the name in Settings.

Messages and their fixes: [GitHub troubleshooting](#github-troubleshooting).

### The per-seat links

Each lab PC opens its own fixed link:

```
http://HOST:8000/room/study?participant_label=SEAT&welcome_page_ok=1
```

`HOST` is the machine that runs the session, `8000` the lab's port, `study` the
room, `SEAT` that computer's seat label. `welcome_page_ok=1` skips oTree 6's
Welcome page, so the seat joins with no click.

**Put this exact link on each lab computer once**, as the browser homepage or a
bookmark. It is always active: before a session exists it shows a wait page that
moves on by itself. When a participant opens it, that seat turns green on the
experimenter's monitor.

A study that uses another room needs links to that room
(`/room/THEIRROOM?participant_label=SEAT&welcome_page_ok=1`). The launch screen
warns when the room is not `study` and shows the right link.

### The port

Each lab has a **Default port** (Settings, Labs, the lab's pen, next to the
address; 8000 when unset). Participant computers must be able to reach it, so
check your lab's firewall: another port may need your IT department.

- **After changing it, export the participant-PC shortcuts again** and update any
  script of your own that expects a port. Exported shortcuts use the lab's port.
- Ports below 1024 can need administrator rights. The launcher does not ask for
  them: Launch stays off and the screen says the computer does not allow that
  port.
- oTree serves plain `http` on any port, also 443.

### Advanced: scripts, websites and values

**Settings > Advanced: scripts, websites and values > Edit** sets what a lab
offers experimenters in **Advanced** on the main page. It shows one lab at a
time, this computer's lab first.

- **Scripts** run on launch, each in its own terminal window. **Add script**: a
  name, the text to run (several lines are fine), the **Default position**
  (before or after oTree) and **Then** (see the
  [appendix](#appendix-for-script-writers)). **Try it** runs the saved text once,
  now.
- **Websites** open in a new browser tab on launch. **Add website**: a name and an
  `http://` or `https://` address.
- **Values** are environment variables that oTree and scripts are told. Three are
  built in: **Computers to start** (seats a script should start; scripts only),
  **Lab session number** (oTree and scripts) and **Data folder**
  (`OTREE_DATA_FOLDER`). **Add value**: a variable name, a name staff see, a
  starting value, a short description and **This is a folder** for a Browse
  button. Names the launcher sets itself (`DB_*`, `OTREE_ADMIN_*`, `OTREE_LAB_*`
  and others) and names a launch depends on (`PATH`, `PYTHON*`, `HOME`, `TEMP` and
  similar) are refused, whatever their capitals.

**Each row has one box, For staff:**

| Choice | What staff get |
|---|---|
| **Off** | Hidden. A config that already uses that script, website or variable keeps it. A built-in value that is Off is off in every config. |
| **Available** | Listed under **Ready to add** in Advanced. |
| **On by default** | In every launch unless staff take it out. |
| **Always on** | In every launch; staff cannot take it out. A lock shows on its row. |

- **The box saves at once.** New scripts and websites start as Available,
  Computers to start and Lab session number too, Data folder starts Off.
- **Always on** does not stop staff typing today's lab session number or
  choosing today's seats.
- **Staff can change the value**, in a value's Edit form: untick it to fix the
  value you typed. It then needs a value.
- On by default and Always on also apply to configs saved earlier and to one-click
  shortcuts.
- **Staff may add their own: scripts, websites, values**, at the bottom. Scripts
  and websites are allowed unless you untick them; values only when you tick it.
  What a config already has stays.
- It is saved in `lab_info.json`: copy that file to the other computers as usual.
  It is a convenience, not a lock: anyone with that file can change it.

### Updating the launcher

**A dot on the gear means a new version exists** (checked at most once a day).
**Click Update** at the bottom of Settings, then **quit and reopen the
launcher**. **Check for updates** checks now. A launcher that was downloaded
instead of cloned shows a link to GitHub instead.

If files of the launcher were changed on this computer, the update stops and
lists them; **Discard these changes and update** keeps a copy in `data/retired/`
and updates. Your `data/` and `local/` folders are never touched.

## 3. Experimenter

Three steps: add your folder, save or pick a config, launch.

### Add your experiment folder

- **Click Browse** and pick your oTree project folder. To type or paste a path,
  click the pen next to the folder name (or "paste the full path" when none is
  chosen) and press Enter.
- **Or click GitHub** (only there if your lab manager set it up): see
  [Bring your study to the lab with GitHub](#bring-your-study-to-the-lab-with-github).

The launcher always opens with no project chosen: save a config or a one-click
shortcut to come back in one click.

If the project is not lab-ready yet, **click Get ready for the lab**. It adds the
launcher's block to the end of `settings.py`, after a backup.

### Bring your study to the lab with GitHub

`<your-org>` is the lab's GitHub organisation, `<study-repo>` your study's
repository in it.

1. **On GitHub, click + -> New repository.** Owner: **`<your-org>`**, a name
   (this is `<study-repo>`), **Private**, **no README, .gitignore or licence**.
2. **Push your study folder into it.** Not yet a git repo:

   ```
   git init
   git add .
   git commit -m "First version of the study"
   git branch -M main
   git remote add origin https://github.com/<your-org>/<study-repo>.git
   git push -u origin main
   ```

   Already a git repo (for example on your personal GitHub)? To make one
   `git push` update your copy and the lab copy:

   ```
   git remote set-url --add --push origin <your current URL>
   git remote set-url --add --push origin https://github.com/<your-org>/<study-repo>.git
   git push origin main
   ```

   **Run the first line too**, or git stops pushing to your own copy. `git remote
   -v` should show two `(push)` lines.
3. **On the lab PC: click GitHub** (next to Browse), **pick the study from the
   list** (or type its name, or paste a GitHub link), **pick your name under
   Researcher and press Enter.** The study is saved in the launcher's `local/`
   folder and selected. If the dialog stays open, do what it says in bold and
   press **Retry** (see [GitHub troubleshooting](#github-troubleshooting)).
   **Use that folder** selects a study that is already on this computer.

#### Keep it up to date

The launcher checks GitHub each time you select the study and never changes your
files by itself.

- **"A newer version of this study is available on GitHub." Click Git pull.** The
  lab block is kept (*Updated, lab support kept.*). **Check the newest commit
  shown is the version you expect.**
- **A file was changed on this computer and online, or someone committed on the
  lab PC: click Get a fresh copy.** It downloads the study again under the same
  folder name, so configs and shortcuts keep working. The old folder remains as a
  backup, renamed `RETIRED_<study-repo>_<date>`: copy over what you need (a seat
  list, for example), then delete it. Other choices there: **Show what's
  different**, **Keep this version and launch**, **Discard my edits to these files
  and update** (keeps a `.bak` of each file).
- **Do not edit study files on the lab PC, and never force-push.** Edit on your
  own computer, push, then Git pull in the lab.
- **Commit the lab block into your repo**: click **Get ready for the lab** on your
  own computer and commit `settings.py`. It does nothing outside the lab.
- **Tag the version that ran a session**: `git tag -a session-2026-10-01 -m
  "Pilot"` then `git push origin --tags`.

#### GitHub troubleshooting

| Message | Fix |
|---|---|
| **Check the name, or use another GitHub login.** | **Pick the study from the list.** Check the repo is owned by `<your-org>` and this PC's token is for that organisation. GitHub answers the same for a missing repo and one the login cannot see. |
| **Add a GitHub login for this computer.** / **Could not check for a newer version: the login was not accepted.** | The token expired, was revoked or is missing. **Click GitHub login…** and add a valid one. |
| **GitHub did not accept this token (mistyped, expired or revoked). Nothing was saved.** | Paste it again, or make a new one. |
| **GitHub did not answer in time. …** | **Allow the Keychain or Credential Manager window**, then Retry. |
| **The GitHub token … expires on …** | **Renew it** ([GitHub](#github)). |
| ***file* was changed on this computer and in the newer version.** | **Get a fresh copy.** Make needed edits on your own computer instead. |
| **This folder has its own commits, so sort it out with Git or get a fresh copy.** | **Get a fresh copy**; whoever committed should push from their own computer. |
| **Could not reach GitHub** | Check the network; ask IT to allow `github.com` over HTTPS. |
| **This folder is not a git repo.** | The folder was copied: get it with the **GitHub** button. |
| **This computer's login sees no repositories in `<your-org>`** | The token is for another organisation, or waits for approval. |
| **Not saved: git on this computer has no credential store set up …** | Install Git for Windows with its default options; on a Mac use the Mac's own git. Otherwise clone once in *Git Bash* / *Terminal* with the token as the password. |

### Save or pick a config

A config is your study's saved setup (folder, lab, database, seats, Advanced).
**Pick one from the list on the left** to load it, or **click Save config...**
(top right) to save what is on screen. **Save one-click shortcut** next to it
makes a desktop shortcut that launches a saved config without opening the
launcher. An amber dot after the config name means unsaved changes.

When the config is unsaved, **Before you launch** shows a small save form. It is
about the launcher config only: the study runs and saves its data normally either way.

- **For a new config, check the name, type or pick a researcher and click Save.**
  It saves right away and does not launch; the form turns into "Saved as <name>".
- **For an edited saved config, click Save as new** (the next version,
  "Dictator study v2") **or Replace <name>**, which also changes what its
  one-click shortcut runs.
- **Launch** never saves. Launched without saving, the same form shows again
  on the launched screen and saves exactly the settings that ran (marked as run
  then); History keeps "<name> (changed)" or "(unsaved)" for that launch.
- After a save the form offers **Save shortcut...** to make the one-click
  shortcut for that config (not offered for a lab config on another port).
- Settings identical to another saved config launch as that config.

If you switch config, delete, quit or close the window with unsaved changes, the
launcher asks **Save / Discard / Cancel**. In a plain browser tab you only get
the browser's own "Leave site?" question.

**Old configs.** A deleted config and the version a Replace overwrote are kept.
**To get one back: Settings > Old configs, choose it, click Recover.** If the name
is taken it comes back as "<name>-RECOVERED". The notice after Delete or Replace
also has an **Undo** button for about 20 seconds. **History > Config edits**
lists each Replace, script Edit, delete and recover, field by field.

**History and Quit** are at the bottom of Settings. Quit closes the launcher
only: a launched study keeps running.

A config saved with the lab's default room follows the lab if that default
changes later. A config saved with a room of its own keeps it.

### The oTree project section

- **View settings.py block** shows the lab support block, to copy or add it.
- **Remove lab support block** takes only the launcher's block out of
  `settings.py`, after a backup in the study's `lablauncher_backups` folder.
  Click **Get ready for the lab** to add it back.
- **Branch / Check branches** (only when the lab ticked **Allow experimenters to
  switch branches** in Settings > GitHub): **Check branches, then Switch** on the
  branch you need. It refuses when the folder has changes of its own and names the
  files. A folder not on its usual branch says so in amber (*On branch
  lab-2026-11-10, not master.*): **switch back after the session**.

### Launch

1. **Click Launch** (bottom right). **Before you launch** lists what will happen
   and any problems.
2. **Fix any must-fix item**; Launch turns back on. With only warnings, the
   button reads **Launch anyway**.
3. **Click Launch.** The server starts, the screen shows **Session running** and
   the oTree admin page is sent to the browser (**Open dashboard** opens it
   again).

Before you launch groups what will happen: **Where** (lab, port, room, the link
for the participant computers), **Values for this launch**, the steps in order,
**Browser pages that will open** and **Environment variables set** (**Show
values** shows them, secrets masked). Hover a page name for its address.

- **A newer version of the study on GitHub** adds an amber line with **Git pull**.
  Pull there, or launch as it is.
- **The port** shows as a pill on the Lab card: *(lab default)*, *(default)* or
  *(this config)*. **Click the pen to type a port** for this config, **Use the
  default** to go back. Save the config to keep it. Choosing another lab drops a
  typed port. On a port that is not the lab's default, the summary gives the link
  to use instead of the lab's shortcut.
- **"Port 8000 is in use: a session or another program is already running on
  it."** means a session is running. **Close its server window, then click
  Re-check.** The launcher never resets the database of a running session.
- **Participant link check.** After the start, the launcher checks that the lab
  you selected is this PC and that the server answers there. A cross (**Selected
  lab is not this PC**, **Server not answering**, **Address only works on this
  PC**, **No server address**, **Address name not found**) usually means this
  PC's address changed: **in Settings > Labs, change that lab's "IP address or
  host"**, or select the right lab. Hover the line for details. If other PCs
  still cannot join, allow the port through the firewall.
- **Launch failed.** **Click See activity log** next to it: the log opens at the
  error.
- **The server window** stays open when the server stops, so you can read an
  error. To restart with the same settings, use that window (`otree prodserver`
  plus the port): a new terminal lacks the launcher's settings and oTree falls
  back to SQLite.
- **A study can end its own server** by exiting with exit code **42**, for
  example an End session button calling `os._exit(42)`. The server window then
  closes. On a Mac, Terminal's profile ("When the shell exits") decides whether
  it disappears.

### Advanced

The **Advanced** card under Database names what this launch does besides
starting oTree: **On launch** (the steps in order), **Asks you for** (what you
fill in at each launch) and **Sets** (values saved in this config). **Want to
run your own script?** and **Add a website** open Advanced with that form ready.

**Click Open (or Change)** to open Advanced over the page: the **Launch timeline**
on the left, **Add your own** and **Ready to add** on the right. **Done** closes
it.

![Advanced: the Launch timeline on the left, Add your own (Script, Website, Value) and Ready to add on the right](screenshots/advanced_sheet.png)

**Launch timeline**, top to bottom: scripts, **Reset database** (when ticked on
the Database card), **Launch oTree server**, then the browser pages.

- **In the timeline means on.** **The x takes a row out** of this launch; it goes
  to **Ready to add**, where **Add** puts it back.
- **Use the arrows to change the order.** Reset database and Launch oTree server
  move together. The oTree admin page cannot go above Launch oTree server.
- **Show** opens a row: a script's text, or a website's address with **Copy link**
  and **Open**. In the Tk window a script row has **Show script**, and a website
  row has a copy icon and an eye icon that writes the address out.
- *From the lab* or *Yours* says where a row comes from. A lab row you changed
  has **Use lab default** to follow the lab again.
- **A lock instead of the x** means the lab keeps that step in every launch.
- **Edit** on your own script changes its name, text, Then rule and port. On a
  saved config the edit is saved to the config straight away; on an unsaved one it
  stays on the form until you save.
- **A website before oTree opens straight away; after oTree, once the server is
  ready.** If a script fails, nothing after it opens.

**Add your own** has up to three tiles, **Script**, **Website** and **Value**.
Each opens a short form that says what it does.

- **Script** asks for a name, what to run, **When** (before or after oTree
  starts) and **Then**. **Add to timeline** puts it in. **What a script can read** lists the
  variables it gets.
- **Website** asks for a name and an address. It goes last; move it with the arrows.
- **Value** asks for a variable name and a value, for this config only.
- A tile your lab does not allow is not there, and a line under the tiles says so.
- If a form has something typed in it, closing Advanced asks first: **Keep
  editing** or **Discard**.

**Ready to add** lists everything not in this launch: what the lab offers and your
own things you took out. **Add** puts one in; your own have **Delete**.

**Save the config to keep these choices.**

### Values: computers to start, lab session number and variables

A **value** is something oTree and your scripts are told at launch, as an
environment variable. The values in use are listed under **Values for this
launch** in Advanced; **Add** the others from **Ready to add**.

**Computers to start and Lab session number are asked at each launch.** What you
give is never saved in the config; History keeps it. Every other value is typed
once in Advanced and saved with the config.

**Computers to start** is for scripts that start lab computers. On the Lab card,
under **Room layout**:

- **Click Select seats**, then **type a number**: that many seats are picked from
  the top of the lab's seat list. **Click seats on the map to swap them.** Click
  Select seats again to turn it off.
- With **Participant list** on **Edit for this run**, **choose what a click does**
  with the switch above the map, **Clicks choose: Computers to start |
  Participant list**.
- Blank means no computers. It never changes the oTree room or the participant
  list.

Before you launch reads the seats back, with **Change** to return to the Lab card.

**Lab session number:** **type it in the box at the top of Before you launch**.
Letters, digits, spaces, hyphens, underscores and dots, at most 40 characters
(`217`, `217b`). Blank is fine. oTree and scripts get it as `OTREE_LAB_SESSION`.
To store it in your data, see the [appendix](#appendix-for-script-writers).

**Other variables** (lab values and your own):

- **Type a value in its box.** For a folder, **Browse...** picks one. Only a value
  with something in its box is set.
- *set by the lab* means the lab fixed the value: you cannot change it.
- A name holding PASS, PWD, SECRET, TOKEN, KEY or CREDENTIAL is masked on screen,
  in the activity log and in History. It is still stored in plain text in
  `data/saved_configs.json`, like passwords.
- A folder that does not exist gets a warning, not a block.
- **`OTREE_DATA_FOLDER`** is for the Download data button of the
  [oTree-Template](https://github.com/juliantait/Template_oTree) experimenter
  dashboard. It saves the files into `SENSITIVE`, `ANONYMOUS` and `PAYMENTS`
  subfolders of that folder and never overwrites a file. The folder must exist on
  the computer running oTree. **Keep it outside your study folder**, so bank
  details never end up in git.

### The one-click shortcut

**Double-click it to launch its saved config** and open the oTree monitor, with
no launcher window. It stops or asks only when it must:

- **When oTree is not found, it stops** and says how to install oTree for the Python it
  used. **Install oTree, then save the shortcut again.** A shortcut remembers
  which oTree the launcher used when you saved it.
- **When a session is already running** (the port is in use), it stops.
- **It asks Launch anyway?** for a database that cannot be reached, a room that is not the
  lab's default, or **Could not check GitHub for updates**. **Cancel** changes
  nothing. (On Windows the buttons read Yes / No.)
- **When a newer version of the study is on GitHub, choose Git pull** to update
  and launch, launch the version on this computer, or cancel. On Windows, **Yes =
  Git pull, then launch**, No = launch as it is. If the folder has edits of its
  own, it can only launch as it is or cancel: **sort it out in the launcher (Get a
  fresh copy) and run the shortcut again.**
- **When Computers to start or Lab session number is in use, it asks** for them
  in a small box. Blank is fine; Cancel means no launch.

**When the shortcut cannot start**, the box says why. **A renamed or deleted
config** gives "No saved config named ..." with the configs that exist: **Open
the launcher**, pick or recover the config, and **click Save one-click shortcut
again**. A config recovered as "<name>-RECOVERED" needs a new shortcut. **Delete
this shortcut** removes it.

## 4. Screens

### The main window

![The oTree Lab Launcher main window](screenshots/main_page.png)

*Configs on the left, the project, database and Advanced cards in the middle, the
Lab card on the right, Launch at the bottom right.*

### The default run path

**Launch** uses the lab default setup, so you only add your project and launch.

**1. Add your experiment folder.**

![Adding your experiment folder with Browse](screenshots/howto_1_browse.png)

**2. Make it lab-ready, if asked.**

![The 'not lab-ready yet' popup with Get ready for the lab](screenshots/howto_2_makeready.png)

**3. Launch.**

![The ready project screen, click Launch](screenshots/howto_3_launch.png)

Studies built on the [oTree-Template](https://github.com/juliantait/Template_oTree)
also have a live monitor at `/experimenter_dashboard` on the same server. The
launcher does not add it to other studies.

![The oTree-Template's experimenter dashboard](screenshots/monitor_dashboard.png)

*A demo session with invented participants: green has finished, red ended early,
amber has stalled.*

## Appendix: for script writers

**How a script runs.** In its own window (minimised on Windows), titled `oTree
script: <name>`, started in the project folder. Its text runs as a batch file on
Windows and with `sh -e` on Mac and Linux, from a temporary folder, never from
your project. The window closes on exit code 0 and stays open on any other code,
so you can read the error. The launcher does not capture a script's output:
**look in that window**.

**Then** sets when the launch moves on:

- **Carry on** starts it, watches it for 3 seconds and goes on.
- **Wait until finished** waits for it to end (up to 5 minutes).
- **Wait until a port answers** waits until a web request to that port gets an
  answer (up to 1 minute). If the port already answers, the script is not started,
  so a second launch does not start it twice.

**A failure stops the launch.** A non-zero exit, a port that never answers or a
wait that runs out stops everything, also after oTree has started: no later
script runs and **no browser page opens, the admin page included**. Anything
already started keeps running: close oTree's window before launching again. The
one-click shortcut does the same.

**The summary marks each row:** ✓ checked (*finished, exit code 0*, *port 9000
answering*), ○ all that could be known (*started, still running after 3 s*,
*sent to the browser*), ✗ failed (with the exit code and the window title),
– not run because an earlier step failed.

**What the launcher cannot see:**

- A script that ends with exit code 0 although something went wrong counts as
  finished. On Mac and Linux, `sh -e` stops at a failed command (add `|| true` to
  one that may fail). **Windows batch files count only the last command's exit
  code**: write `cd /d folder || exit /b 1` for a step that must not fail.
- A crash after the launch was confirmed is not tracked.

**What a script gets.** Your normal environment, plus `OTREE_LAB_PORT`,
`OTREE_LAB_ROOM`, `OTREE_LAB_PROJECT` and the values in use. Never
`DATABASE_URL` or the admin password. Computers to start arrives as `LAB_SEATS`
(`A1,A2,A5`) and `LAB_SEAT_COUNT`, for scripts only.

- Values arrive as environment variables, never pasted into your text. On Mac and
  Linux keep them in quotes: `"$LAB_SEATS"`.
- A value not in use is removed from the environment, with no warning.
- Windows has no empty variables: with no seats `LAB_SEATS` is not defined and
  `%LAB_SEATS%` stays as that literal text. **Check `LAB_SEAT_COUNT` first.** A
  blank lab session number is not set on any computer.

**Reading a value in oTree.** Values are fixed when the server starts; a change
needs a relaunch. The launcher does not check whether your study reads them.

```python
import os
os.environ.get('OTREE_DATA_FOLDER', '')
```

To store the lab session number with your data, add this to
`SESSION_CONFIG_DEFAULTS` in `settings.py`:

```python
lab_session=os.environ.get('OTREE_LAB_SESSION', '')
```

Read it with `player.session.config.get('lab_session')`; it is in the wide export
as `session.config.lab_session`. On oTree's Create session page it shows as a box
under Configure session; a change there applies to that session only.

# Changelog

What changed in each version of the Garmin extension for Claude. The newest version is at the top.
Each section becomes the notes of its GitHub release, so write it for the people who use the extension.

## [Unreleased]

### Changed
- Every release now comes with notes on what changed.
- New versions can be tested first as test versions (for example `1.4.0-beta.1`). Claude
  never offers a test version as an update.
- If you installed a test version, Claude offers the real release once it's out.

## [1.3.1] - 2026-12-02

### Added
- **Weather forecast for planning training.** Ask things like *"Plan my week around the
  weather"* or *"What's the weather going to be like for my race in Roth on Sunday?"*. The
  forecast combines 7 weather models (ECMWF, NOAA GFS, DWD ICON, Météo-France, UK Met Office,
  MET Norway, GEM). Each day shows the models' median, the chance of rain (how many models
  expect rain) and how much the models agree. It covers where you last trained outdoors, or
  any place you name, up to 16 days ahead.
- The dashboard calendar uses the same combined forecast. Hover over a day's weather to see
  the rain chance and how sure the forecast is.

### Changed
- *"What's on my training calendar?"* now also lists workouts planned on intervals.icu
  (Wahoo), if you connected it, as well as your Garmin calendar.

## [1.3.0] - 2026-12-02

### Added
- **The extension updates itself.** When there's a new version, Claude tells you and asks.
  Say yes and it installs it; then quit Claude completely and open it again. You no longer
  have to drag in a file, and the tools you set to *Always allow* stay that way.
- You install this version once more by hand (Settings → Desktop app → Extensions, or
  Settings → Extensions in older versions of Claude). Later versions install themselves.

### Notes
- An update that needs new libraries still comes as a file to install by hand. Claude
  tells you when that happens.

## [1.2.0] - 2026-12-02

### Added
- **Bike workouts for a Wahoo KICKR.** Connect a free intervals.icu account (you paste its
  API key into a page in your browser, never into the chat) and Claude can plan bike
  workouts there. They appear in the Wahoo app on your phone and run on your KICKR in ERG
  mode. No Zwift needed.
- **Dashboard calendar in the style of intervals.icu:** one row per week with weekly totals
  (time, load, distance, climb, fitness and form) and a card for every activity with its lap
  profile. Planned workouts from Garmin and intervals.icu are shown too, and a weather
  forecast is shown for the coming days. The yearly heatmap is on top.
- **Map on the activity page.** A marker on the map follows your mouse over the charts.
- **Fitness tab:** fitness, fatigue and form are now one chart with a shared time axis.
  Hover over a day to see its values and that day's activities.

### Changed
- Tools are marked as read-only, writing or deleting, so you can set the read-only ones to
  *Always allow* and keep approval for the rest.
- The race time charts no longer hide one line's label behind another.

## [1.1.0] - 2026-11-19

### Changed
- **Better race time predictions.** The model now finds the hard part inside a run, for
  example a 5 km test after a warm-up, instead of only looking at whole runs. How hard an
  effort must be to count now depends on its length. Runs marked as a race in Garmin always
  count. Your easy runs adjust the prediction as your fitness changes.
- The dashboard explains the predictions and shows the max heart rate they use.
- The cycling VO2max tile now has a 180-day chart like the other tiles. Long tooltip rows no longer wrap.
- The README is easier to follow, with example questions by topic.

## [1.0.1] - 2026-11-17

### Fixed
- *"Update Garmin"* now shows the downloaded file in Explorer or Finder instead of trying to
  open it (Windows didn't know to open it with Claude).

## [1.0.0] - 2026-11-17

First version as a one-click Claude Desktop Extension for Mac and Windows.

### Added
- **Install by opening one file.** Claude downloads Python and everything else it needs.
- **Sign in to Garmin in your browser.** Your password goes straight to Garmin and never
  through the chat, and two-step verification works. Only a sign-in token is kept on your
  computer.
- *"Get started with Garmin"* in Claude's + menu signs you in and gives example questions.
- **Read your data:** sleep, HRV, training readiness, Body Battery, activities with laps and
  heart rate zones, training status, VO2max, race predictions, FTP.
- **Plan workouts:** structured run, bike and pool swim workouts on your Garmin calendar.
- **Join activities that were split by accident** into one, which also syncs to Strava.
  Download, merge and upload .fit files, and delete activities (only after you say yes,
  and a backup is saved first).
- **Local training dashboard** (*"Open my training dashboard"*): trends, calendar, race
  predictions, and pool swims shown as intervals with per-length strokes and SWOLF.
- *"Update Garmin"* checks for a newer version.

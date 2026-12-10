# Typhoon Jebi, 4 September 2018

The two signals of the typhoon watch, as they were on the day Jebi crossed Osaka Bay. The
dashboard replays them through the watch ("Replay Typhoon Jebi (2018)").

`bst_1821.txt`: the lines of the Japan Meteorological Agency's RSMC Tokyo best track for
cyclone 1821, from 3 September 00:00 UTC to 4 September 12:00 UTC, copied unchanged from
`bst_all.zip` (https://www.jma.go.jp/jma/jma-eng/jma-center/rsmc-hp-pub-eg/besttrack.html).
Columns: time (yymmddhh, UTC), indicator, grade, latitude and longitude in tenths of a degree,
central pressure (hPa), maximum sustained wind (kt), direction and longest radius of 50 kt
winds (nautical miles), shortest radius of 50 kt winds, the same two for 30 kt winds, and `#`
at landfall. 50 kt is the 25 m/s of the storm area, 30 kt the 15 m/s of the gale area.

`rjbb_wind.csv`: the wind reported by Kansai International Airport (RJBB) in its METAR
reports that morning, from the Iowa Environmental Mesonet archive of Iowa State University
(https://mesonet.agron.iastate.edu/request/download.phtml?network=JP__ASOS). The station
stopped reporting after 04:30 UTC and came back at 09:30 UTC.

What this is not. The best track is the agency's analysis made after the season, not the
bulletin it issued that day: the positions are the final ones. The wind is an airport report,
the kind of record wellbian builds on, not wellbian's own consensus: wellbian has no history
for 2018. The replay hands both to the same code that reads the live sources, and a disaster
attested from it is marked simulated.

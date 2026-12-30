#!/usr/bin/env bash
# Build a tiny unencrypted DVD-Video image for the end-to-end CI jobs.
# Two titles of interlaced PAL video, each with 5.1 AC-3, LPCM and a VobSub
# track, and black bars at the sides. Needs ffmpeg, dvdauthor and genisoimage.
#
#   make_test_disc.sh <output.iso>
set -euo pipefail

out=$(realpath "$1")
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
export VIDEO_FORMAT=PAL

ffmpeg -v error -f lavfi \
    -i "color=black@0:s=720x576,format=rgba,drawbox=x=200:y=450:w=300:h=60:color=white@1:t=fill" \
    -frames:v 1 sub.png
cat > sub.xml <<'X'
<subpictures><stream>
  <spu start="00:00:02.00" end="00:00:05.00" image="sub.png" transparent="000000"/>
</stream></subpictures>
X

title() { # <file> <seconds>
    ffmpeg -v error -f lavfi -i "testsrc2=s=608x576:r=50" -f lavfi -i "sine=r=48000" -t "$2" \
        -filter_complex "[0:v]pad=720:576:56:0,tinterlace=interleave_top,fieldorder=tff[v];[1:a]asplit[a][b];[a]pan=5.1|FL=c0|FR=c0|FC=c0|LFE=c0|BL=c0|BR=c0[s]" \
        -map "[v]" -map "[s]" -map "[b]" \
        -c:v mpeg2video -flags +ildct+ilme -g 15 -b:v 2500k -maxrate 8000k -bufsize 1835k -aspect 16:9 \
        -c:a:0 ac3 -b:a:0 448k -c:a:1 pcm_dvd -ac:a:1 2 \
        -f dvd -packetsize 2048 -muxrate 10080000 raw.mpg -y
    spumux -s 0 sub.xml < raw.mpg > "$1"
}
title a.mpg 14
title b.mpg 11  # HandBrake ignores titles under 10 s

cat > disc.xml <<'X'
<dvdauthor><vmgm/><titleset><titles>
  <video format="pal" aspect="16:9"/>
  <audio lang="de" format="ac3"/><audio lang="en" format="pcm"/><subpicture lang="de"/>
  <pgc><vob file="a.mpg" chapters="0,8"/></pgc>
  <pgc><vob file="b.mpg" chapters="0"/></pgc>
</titles></titleset></dvdauthor>
X
dvdauthor -o dvd -x disc.xml
genisoimage -quiet -dvd-video -V TEST_SHOW_S01_D1 -o "$out" dvd

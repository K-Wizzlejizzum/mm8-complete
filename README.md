# Mega Man 8 - Complete

A fan project that turns **Mega Man 8 (USA, PlayStation, SLUS-00453)** into the most complete edition of the game.

Made with AI assistance; see [Disclaimers](#disclaimers).

## What it adds

**From the Sega Saturn version**

- The Wood Man and Cut Man fights
- Bonus Mode, with its illustrations, sound test and voice test
- The Saturn versions of the music, with a choice of PlayStation or Saturn music for the whole game or stage by stage
- The Saturn's enemy layouts, with a choice between the two consoles' versions
- The Saturn's water effects, lifebar, Robot Master intro name colors and attract mode demos

**From the Japanese versions (optional)**

- The Japanese intro, logo, voices, movies, ending song and credits, with the Japanese names in the English text
- English subtitles for the story movies (v1.1.0 covers the first two; the other two come with the next release)
- The Battle & Chase and Super Adventure Rockman adverts

## How to use

Download the latest `mm8-complete-vX.Y.Z-windows-x64.zip` from [Releases](https://github.com/K-Wizzlejizzum/mm8-complete/releases). The builder adds the content to your own copy of the game; it contains no game data.

### What you need

- Windows 10 or 11 (64-bit). Nothing to install: Python and the compiler are included.
- About 1.5 GB of free disk space while it runs.
- Complete BIN/CUE dumps of **both US discs** (every track; one .bin per track or one .bin for the whole disc, each with its .cue):

| Disc | Track | MD5 (Redump) |
|---|---|---|
| Mega Man 8 (USA), PlayStation, SLUS-00453 | 1 (data) | `4e9e6dcf27ea0e15c5f4d1f93c800378` |
| | 2 (audio) | `a75dcbb5c831a966c47563e7ea4150c9` |
| | 3 (audio) | `2d7b5e8e94a91bf5423b2356f6a34863` |
| Mega Man 8 (USA), Sega Saturn, T-1216H V1.000 | 1 (data) | `a4d575cd681b7d7c88b45d639ed7ffb7` |
| | 2 (audio) | `a2201327867523e4e31de62c445e2996` |

- **Optional, for the Japanese content:** dumps of **both Japanese discs**, made the same way. The builder needs both or neither; with only one it stops.

| Disc | Track | MD5 (Redump) |
|---|---|---|
| Rockman 8: Metal Heroes (Japan), PlayStation, SLPS-00630 | 1 (data) | `344c936c22eae6366af2ba77ddab2a29` |
| | 2 (audio) | `6edb62869b5d6adf05b4aadebe99d617` |
| | 3 (audio) | `f0e12267d54a0e3ea83627c2dc7484c2` |
| | 4 (audio) | `2d7b5e8e94a91bf5423b2356f6a34863` |
| Rockman 8: Metal Heroes (Japan), Sega Saturn, T-1214G V1.001 | 1 (data) | `afa3fc604ddbcb5783f778d2634c5064` |
| | 2 (audio) | `6edb62869b5d6adf05b4aadebe99d617` |
| | 3 (audio) | `cdbf5a1dcb5d6c86adda6507177e463a` |

Track 1 of each disc must match, and a missing or extra track stops the builder. An audio track with a different MD5 only gives a note (most home rips don't correct the drive's read offset; redumper, DiscImageCreator or MPF give an exact match). Convert .chd, .pbp, .ecm or a combined image without a .cue to BIN/CUE first (for a .chd: `chdman extractcd -i "game.chd" -o "game.cue"`); an .iso can't hold this game.

### Steps

1. Unzip the whole folder somewhere you can write to (e.g. Desktop or Documents, not "Program Files").
2. Copy your disc folders into `discs` and rename them: `psx` (US PlayStation) and `sat` (US Saturn). For the Japanese content, also add `psxjp` (Japanese PlayStation) and `satjp` (Japanese Saturn).
3. Double-click `Build Mega Man 8 - Complete.bat`. It checks the discs, then builds (usually one to two minutes).
4. When it says "Done", the game is in `output`: `Mega Man 8 - Complete.cue` and its `.bin` files (three, or five with the Japanese discs). Keep them together and open the .cue in your emulator (DuckStation is recommended). "(matches the tested build)" after the printed MD5 means your image is byte-identical to the tested one.

To burn a build made with the Japanese discs, use an 80-minute CD-R: it runs about 79 minutes.

`HOW TO BUILD.txt` in the zip has the same steps and a troubleshooting list.

### Windows SmartScreen

The builder is not code-signed, so Windows may say "Windows protected your PC" the first time: click "More info", then "Run anyway". If your antivirus quarantines a file in `builder`, restore it and unzip again.

### Compiler source

The builder includes GCC and GNU Binutils (free software under the GNU GPL). Their complete source code is in the [Compiler source release](https://github.com/K-Wizzlejizzum/mm8-complete/releases/tag/gcc-12.4.0-source) as `mm8-complete-gcc-12.4.0-source.zip`. The other bundled programs (Python, NumPy, Capstone, pycdlib) and the DejaVu font letters used for the subtitles keep their own licenses, in the zip's `licenses` folder.

## What's next

### Japanese Content

1. Add ability to choose between the English and Japanese names in the logo, dialogue, and items. Combined with the audio choice, this effectively creates an "Undub"

### Quality of Life Changes

2. Review HUD transparency
3. Overhaul the bolt/shop system to allow for all items to be purchased in a single playthrough
4. Assess the need for a full re-translation
5. Fix any grammatical issues with the dialogue

### Cleanup & Optimizations

6. Assess feasibility of improving selection response time, screen transition time, and load time
7. Assess feasibility of Mac and Linux versions of the builder
8. Add a license so others can fork and modify the builder

### Stretch Goals

9. Add standard subtitles for the English dub
10. Add CC/SDH subtitles for both audio versions
11. Add subtitles to the Battle & Chase and Super Adventure Rockman adverts - **On hold until I get the Japanese script**

## This repository

This repository holds only original work:

- `tools/mm8tool.py`: the builder that ports the Saturn and Japanese content and builds the PSX image from your discs (usage in its docstring)
- `tools/helper_map.txt`: the Saturn → PSX function map the builder reads

It contains no copyrighted material: no game data, no game code and no patches. The builder reads everything it needs from your own discs (US PlayStation and US Saturn, plus the Japanese ones if you add them) and builds the PSX image on your machine. Don't share the images it makes.

Commit messages start with `[built]` (built and checked headlessly), `[verified]` (tested in an emulator or on real hardware) or `[docs]`. A `[verified]` commit marks each tested milestone.

## Disclaimers

This is an unofficial fan project. It is not affiliated with, endorsed by or sponsored by Capcom or Sega. Mega Man is a trademark of Capcom; PlayStation is a trademark of Sony Interactive Entertainment; Sega Saturn is a trademark of Sega. These names are used only to identify the games and systems the tool works with.

**AI use:** The code and reverse engineering in this project were done with Claude, an AI model by Anthropic. The project's owner directs the work, makes the decisions and tests every release on real hardware. The English movie subtitles were translated with Claude's help and worded by the project's owner. No AI-generated images, music or voices are used.

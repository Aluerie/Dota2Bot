# 📝 TODO

## 🧊 Really really low priority

- [ ] SourceTV fallback for live matches: when `spectate_friend_game` finds nothing, look for the friend's account id in the GC's public game list (`top_live_matches()`, already in the steam.py fork). Only notable or high-MMR games are listed there, and my friends rarely play those, so it would hardly ever help. Idea from dotabod (`packages/steam/src/source-tv-games.ts`).

## 🎡 TASKS FOR ALL MY BOTS (ALUBOT IREBOT LALABOT DOTA2BOT SHARED)

- [ ] Better logging
- [ ] Double check if we can improve Exception handling (look in D:\CODe\Yoink)
- [ ] Docs: dev-docs folder maybe with some GitHub pages that explain how everything works (for 4 bots and shared utils)
- [ ] Docs: rst-docs with user facing docs (for 4 bots and shared utils)
- [ ] Review everything and file by file
- [ ] Docstrings
- [ ] Emoji double check
- [ ] Maybe write Claude.md ? Would it be useful ?
- [ ] Is DevContainer worth it?
- [ ] A little bit less load on git-actions - I'm afraid my free accounts can hit limits if we keep adding actions - maybe reduce frequency

/* ---------------------------------------------------------------------------------------------------------------------
Nothing reads `dota_constants_items` anymore: the bots get item names from steam.py's `Item` now.
--------------------------------------------------------------------------------------------------------------------- */

DROP TABLE IF EXISTS dota2bot.dota_constants_items;

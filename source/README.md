# Quick Actions QoL

Two quality-of-life changes to the Quick Actions (hotbar) panel:

1. **Draggable** -- the game itself now (0.5.82+) moves the bar by its
   "QUICK ACTIONS" header and remembers where it was put, so this mod
   leaves dragging to the game.
2. **Fighter auto-launch** -- while in combat, locked fighter/fabricator
   hotbar slots fire automatically, one pass every 250-600ms (random). Each slot gets a
   lightning-bolt badge to lock it on or off, and a "FIGHTERS: used/total"
   readout shows the game's own fighter slot count.

Capacity is read straight from the game (the Fighter Control window's
"used/total" header), not inferred from the chat log. Each pass fills the
free slots from the locked slots in hotbar order: a slot keeps firing while
it has charges (fabricators fire their upgrade ranks highest first) and the
next locked slot only gets a turn once it has nothing left to launch.

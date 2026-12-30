# Try it with two people

Two of the four tests fail (`python -m pytest`). Open the room in two browser windows, one of them private, and pick
two nicknames. Then send these messages, the second and the third while A's first turn still runs:

1. **A:** `Fix the failing tests`
2. **B:** press **Join** on A's turn, then `Which modules use average_price?`
3. **B, after the answer, without Join:** `Add type hints to every function in shop/cart.py`

B's question joins A's turn. It is answered there while that turn still works, and the turn goes on. The third message
opens a turn of B's own: both turns run at the same time, each on its own card with the name of the person who asked. It
changes the file that A's turn also changes. The tool makes the changes one after the other. If A's
turn changed the file after B's turn read it, the tool refuses B's `write_file`, and B's turn makes its change again on
the new version.

If you started the image with `--demo`, a script answers, not an AI, and it knows only these three messages.

Then:

4. **Stop one turn.** Press the stop button on the other person's card. Only that turn stops, and the card says who
   stopped it.
5. **Compare.** Start the container again with `--concurrency-contract serial` at the end of the command: every message
   now joins the running turn.

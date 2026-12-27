#!/usr/bin/env python3
"""
A tier list that the whole class builds at once, over nc.

    python3 netcat-tier-list.py [port] [theme] [--log]
    nc <address> 12345                  # on each student's machine

The port is 12345 by default. The theme is what the class ranks: `ecole`
(school life, the default), `plats` or `fruits`; see THEMES.

The students don't get the protocol: they find it by playing, as the deck's
« Client-serveur en direct : nc » asks. It is made to show the three parts of
the deck's definition of a protocol, one small rule each:

- Who speaks first: the server, `BIENVENUE mac-12`. After that, the client
  asks and the server answers, one reply per command; the server never pushes
  anything.
- How a command is written: a word, then what it is about (`VOTE S`). Case and
  accents don't matter: `vote s` and `Suivant` are understood.
- What the server replies: a line that starts with OK or ERREUR. A reply that
  is a list starts with how many lines follow (`OK 4 commandes`).

A session:

    BIENVENUE mac-12
    AIDE
    OK 4 commandes
    SUIVANT    recevoir un élément à classer
    VOTE       classer l'élément reçu
    AIDE       afficher cette aide
    QUITTER    se déconnecter
    SUIVANT
    OK exposés : à classer avec VOTE
    VOTE Z
    ERREUR tier inconnu : S, A, B, C ou D
    VOTE S
    OK vote enregistré : SUIVANT pour continuer
    QUITTER
    OK au revoir

Each OK ends with what to do next, as SMTP's `354 Start mail input; end
with <CRLF>.<CRLF>` does: without it, a student who tried a few things after
`SUIVANT` no longer knew what to do. `AIDE` lists the commands but not what
VOTE takes: a bare `VOTE` gets « ERREUR voter quoi ? S, A, B, C ou D ».
Anything else gets « ERREUR commande inconnue (AIDE pour la liste) ». Once
an item is waiting, `AIDE` names it on its first line, so that the count stays
that of the lines that follow: `OK 4 commandes (exposés : à classer avec VOTE)`.

The server keeps two kinds of state. Each player's: the item they last asked
for, so `VOTE` only means something after a `SUIVANT` (« ERREUR aucun élément :
SUIVANT d'abord »), and a vote goes to that item until the next `SUIVANT`;
voting again changes it. A `SUIVANT` without a vote skips the item for good:
each player gets every item once, in their own order, so that all of them
collect votes. And the class's state: every vote, which only the projected
console shows (no command shows the others' votes: it wasn't useful). An
item's tier is the average of its votes, rounded to the nearest tier; a
machine has one vote per item, so reconnecting doesn't vote twice.

Players go by their machine's name: names typed by students came out improper
on the projected console. The school's DNS has no names for the machines, so
the server asks each Mac for its own name over Bonjour (`dig -p 5353 @<ip> -x
<ip>`). A Mac only answers on its own network: when it doesn't, the player goes
by their IP address. Two connections from the same machine become « mac-12 »
and « mac-12 (2) ».

The server console is meant to be projected. It shows one panel per player, in
a grid laid out for a class of about twelve (4 × 3): the commands they type
(red when the reply is an ERREUR), the item they are on and their IP address;
under the grid, the class's tier list, filling up as they vote. With --log, or
when the output isn't a terminal, it prints a plain log instead: every
connection and every command received. Ctrl+C stops the server and leaves the
tier list in the terminal.
"""

import collections
import curses
import locale
import math
import random
import socket
import struct
import sys
import threading
import unicodedata

# What the class ranks, by theme: things every student has an opinion on.
# School life, not school subjects: those would rank colleagues' courses on the
# projected console.
THEMES = {
    "ecole": (
        "exposés",
        "travaux de groupe",
        "devoirs",
        "tests surprise",
        "examens",
        "journée sportive",
        "course d'école",
        "camp de ski",
        "pause de midi",
        "premier cours du matin",
        "sorties culturelles",
        "cafétéria",
    ),
    "plats": (
        "pizza",
        "sushis",
        "tacos",
        "kebab",
        "raclette",
        "fondue",
        "burger",
        "frites",
        "pâtes",
        "croissant",
        "salade",
        "glace",
    ),
    "fruits": (
        "pomme",
        "banane",
        "fraise",
        "mangue",
        "ananas",
        "kiwi",
        "orange",
        "poire",
        "raisin",
        "pastèque",
        "cerise",
        "abricot",
    ),
}
DEFAULT_THEME = "ecole"
ITEMS = THEMES[DEFAULT_THEME]  # the theme's, once the command line is read

TIERS = ("S", "A", "B", "C", "D")  # best first
TIER_CHOICES = "S, A, B, C ou D"

COMMANDS = (
    ("SUIVANT", "recevoir un élément à classer"),
    ("VOTE", "classer l'élément reçu"),
    ("AIDE", "afficher cette aide"),
    ("QUITTER", "se déconnecter"),
)

# The grid: 4 × 3 panels for the usual class of twelve, more when needed.
GRID_COLUMNS = 4
GRID_ROWS = 3
EVENT_LINES = 1  # connections, under the tier list
# The tier list is the point of the projected console: each tier gets a band
# of three lines, its letter in the middle, as long as the panels above keep a
# few lines each; on a short terminal, one line per tier. (Letters drawn in
# blocks, across the three lines, were hard to read.)
BAND_LINES = 3
BAND_MIN_HEIGHT = 36  # the terminal's height below which bands get one line
LABEL_WIDTH = 9
ITEM_GAP = "   "
HISTORY = 50  # commands kept per player
LOOKUP_SECONDS = 1  # past this, a player goes by their IP address
BONJOUR_PORT = 5353
PTR = 12  # the DNS record type that gives a name for an address


def normalize(text):
    """Lowercase and without accents, so that « SUIVANT » and « Suivant » both match."""
    decomposed = unicodedata.normalize("NFD", text.lower())
    return "".join(c for c in decomposed if unicodedata.category(c) != "Mn")


def local_address():
    """The address of the interface that leads to the network, for the students.

    Connecting a UDP socket sends nothing: it only makes the system pick the
    interface it would route through.
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))  # TEST-NET-1, never actually reached
        return probe.getsockname()[0]
    except OSError:
        return None  # no network: only this machine can connect
    finally:
        probe.close()


def machine_name(address):
    """The machine's short name, « iMac » for « iMac.local », else its address."""
    name = bonjour_name(address)
    return name.split(".")[0] if name else address


def bonjour_name(address):
    """The name the machine gives itself, asked from the machine, over Bonjour.

    A DNS question sent straight to the machine's Bonjour port, from an
    ordinary port: macOS then answers it like a DNS server would.
    """
    ident = random.getrandbits(16)
    reverse = ".".join(reversed(address.split("."))) + ".in-addr.arpa"
    query = struct.pack(">6H", ident, 0, 1, 0, 0, 0)  # one question
    query += b"".join(bytes([len(label)]) + label.encode() for label in reverse.split("."))
    query += b"\0" + struct.pack(">2H", PTR, 1)  # class 1: internet
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.settimeout(LOOKUP_SECONDS)
    try:
        probe.sendto(query, (address, BONJOUR_PORT))
        reply = probe.recv(1500)
    except OSError:
        return None
    finally:
        probe.close()
    try:
        return ptr_answer(reply, ident)
    except (IndexError, struct.error, UnicodeDecodeError):
        return None  # a malformed reply


def ptr_answer(reply, ident):
    """The name in a DNS reply's first answer, if it is one."""
    reply_ident, _, questions, answers = struct.unpack(">4H", reply[:8])
    if reply_ident != ident or not answers:
        return None
    offset = 12
    for _ in range(questions):
        offset = read_name(reply, offset)[1] + 4  # type and class
    offset = read_name(reply, offset)[1]
    kind = struct.unpack(">H", reply[offset : offset + 2])[0]
    if kind != PTR:
        return None
    return read_name(reply, offset + 10)[0]  # after type, class, ttl, length


def read_name(message, offset):
    """A name in a DNS message, and the offset just after it.

    A name is a sequence of labels, each preceded by its length, or ends with
    a pointer to a name earlier in the message.
    """
    labels, end = [], None
    for _ in range(128):  # a bound, against pointers that loop
        length = message[offset]
        if length >= 0xC0:
            end = offset + 2 if end is None else end
            offset = (length & 0x3F) << 8 | message[offset + 1]
        elif length == 0:
            return ".".join(labels), offset + 1 if end is None else end
        else:
            labels.append(message[offset + 1 : offset + 1 + length].decode())
            offset += 1 + length
    raise IndexError("a DNS name that never ends")


def tier_list(votes):
    """The class's tiers, best first: [(tier, [items])], empty tiers left out.

    An item's tier is the average of its votes, rounded to the nearest tier,
    a tie toward the better one. Within a tier, the items keep ITEMS' order.
    """
    rows = {tier: [] for tier in TIERS}
    for item in ITEMS:
        ballots = votes.get(item)
        if ballots:
            average = sum(TIERS.index(t) for t in ballots.values()) / len(ballots)
            rows[TIERS[math.ceil(average - 0.5)]].append(item)
    return [(tier, rows[tier]) for tier in TIERS if rows[tier]]


def plural(count, word):
    return f"{count} {word}{'s' if count > 1 else ''}"


def grid_shape(count):
    """Columns and rows: 4 × 3 up to twelve players, then as square as fits."""
    columns = max(GRID_COLUMNS, math.ceil(math.sqrt(count * GRID_COLUMNS / GRID_ROWS)))
    rows = max(GRID_ROWS, math.ceil(count / columns))
    return columns, rows


def put(window, y, x, text, attributes=0):
    """Writes what fits; curses raises on the last cell of a window."""
    _, width = window.getmaxyx()
    if x >= width or y < 0 or x < 0:
        return
    try:
        window.addnstr(y, x, text, width - x, attributes)
    except curses.error:
        pass


class Player:
    def __init__(self, connection, address):
        self.connection = connection
        self.address = address
        self.name = None  # the machine's name, see TierListServer.identify
        self.items = random.sample(ITEMS, len(ITEMS))  # their own order
        self.seen = 0  # how many items SUIVANT has given them
        self.item = None  # the one VOTE goes to
        self.connected = True
        self.history = collections.deque(maxlen=HISTORY)  # [kind, command], for the grid

    def send(self, *lines):
        self.connection.sendall("".join(line + "\n" for line in lines).encode())


class TierListServer:
    def __init__(self, host, port, grid):
        self.host = host
        self.port = port
        self.grid = grid
        self.players = []
        self.votes = {}  # item -> {machine name: tier}
        self.lock = threading.Lock()
        # What the console shows, behind its own lock so that drawing never
        # waits on a player.
        self.journal_lock = threading.Lock()
        self.panels = {}  # name -> its latest player, in order of arrival
        self.events = collections.deque(maxlen=EVENT_LINES)
        self.how_to_connect = ""
        self.styles = collections.defaultdict(int)

    def start(self):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((self.host, self.port))
        server.listen()

        if self.host == "0.0.0.0":
            listening = f"Serveur à l'écoute sur toutes les interfaces (0.0.0.0), port {self.port}."
            address = local_address()
            if address:
                self.how_to_connect = f"Pour se connecter : nc {address} {self.port}"
            else:
                self.how_to_connect = (
                    f"Pas de réseau : seul nc 127.0.0.1 {self.port}, depuis cette machine, fonctionne."
                )
        else:
            listening = f"Serveur à l'écoute sur {self.host}, port {self.port}."
            self.how_to_connect = f"Pour se connecter : nc {self.host} {self.port}"

        if self.grid:
            threading.Thread(target=self.accept, args=(server,), daemon=True).start()
            curses.wrapper(self.show_grid)
        else:
            print(listening)
            print(self.how_to_connect)
            print("En attente de connexions...")
            self.accept(server)

    def accept(self, server):
        while True:
            connection, address = server.accept()
            player = Player(connection, address)
            threading.Thread(target=self.handle_client, args=(player,), daemon=True).start()

    def results(self):
        with self.lock:
            return tier_list(self.votes)

    # -- What the console shows

    def log(self, text):
        """An event outside the players' commands: connections."""
        with self.journal_lock:
            self.events.append(text)
        if not self.grid:
            print(text)

    def record(self, player, command, reply):
        kind = "error" if reply[0].startswith("ERREUR") else "command"
        with self.journal_lock:
            player.history.append([kind, command])
        if not self.grid:
            print(f"[{player.name}] {command}  →  {reply[0]}")

    def show_grid(self, screen):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        if curses.has_colors():
            curses.use_default_colors()
            # The usual colors of a tier list, TierMaker's pastels where the
            # terminal has them. A band is drawn in reverse video, like the
            # header: the tier's color as the background, the letter in the
            # terminal's own background color. A letter in black, or in any
            # color of the palette, came out in whatever color the theme made
            # of it, sometimes close to the band's.
            if curses.COLORS >= 256:
                bands = (210, 216, 222, 228, 156)
            else:
                bands = (curses.COLOR_RED, curses.COLOR_YELLOW, curses.COLOR_YELLOW, curses.COLOR_GREEN, curses.COLOR_CYAN)
            curses.init_pair(1, curses.COLOR_RED, -1)
            for pair, band in enumerate(bands, 2):
                curses.init_pair(pair, band, -1)
            self.styles.update(error=curses.color_pair(1))
            for pair, tier in enumerate(TIERS, 2):
                self.styles[tier] = curses.color_pair(pair) | curses.A_REVERSE | curses.A_BOLD
        else:
            for tier in TIERS:
                self.styles[tier] = curses.A_REVERSE
        self.styles.update(gone=curses.A_DIM, title=curses.A_BOLD, header=curses.A_REVERSE)
        screen.timeout(250)  # redraw four times a second, and on a resize
        while True:
            self.draw(screen)
            screen.getch()

    def draw(self, screen):
        with self.journal_lock:
            panels = [
                (p.name, p.address[0], p.item, p.seen, p.connected, list(p.history))
                for p in self.panels.values()
            ]
            events = list(self.events)
        with self.lock:
            rows = dict(tier_list(self.votes))
            ballots = sum(len(b) for b in self.votes.values())
        connected = sum(1 for panel in panels if panel[4])

        screen.erase()
        height, width = screen.getmaxyx()

        status = f"{plural(connected, 'connecté')} · {plural(ballots, 'vote')} · Ctrl+C pour arrêter "
        put(screen, 0, 0, " " * width, self.styles["header"])
        put(screen, 0, 1, self.how_to_connect, self.styles["header"] | curses.A_BOLD)
        put(screen, 0, max(len(self.how_to_connect) + 3, width - len(status)), status, self.styles["header"])

        band = BAND_LINES if height >= BAND_MIN_HEIGHT else 1
        list_top = height - EVENT_LINES - 1 - band * len(TIERS)
        grid_height = list_top - 2  # a blank line above the tier list
        if not panels:
            waiting = "En attente des connexions..."
            put(screen, 1 + grid_height // 2, max(0, (width - len(waiting)) // 2), waiting)
        else:
            columns, grid_rows = grid_shape(len(panels))
            cell_width, cell_height = width // columns, grid_height // grid_rows
            for index, panel in enumerate(panels):
                row, column = divmod(index, columns)
                self.draw_panel(screen, 1 + row * cell_height, column * cell_width, cell_height, cell_width, panel)

        for index, tier in enumerate(TIERS):
            self.draw_band(screen, list_top + index * band, band, width, tier, rows.get(tier, []))
        for index, event in enumerate(events):
            put(screen, height - EVENT_LINES + index, 1, event, self.styles["gone"])
        screen.refresh()

    def draw_band(self, screen, y, lines, width, tier, items):
        """A tier's colored label on the left, its items beside it, wrapped
        over the band's lines and centered in it."""
        for line in range(lines):
            label = tier if line == lines // 2 else ""
            put(screen, y + line, 1, label.center(LABEL_WIDTH), self.styles[tier])

        x, room = LABEL_WIDTH + 4, width - LABEL_WIDTH - 5
        rows, row = [], ""
        for item in items:
            candidate = row + ITEM_GAP + item if row else item
            if row and len(candidate) > room:
                rows.append(row)
                candidate = item
            row = candidate
        if row:
            rows.append(row)
        rows = rows[:lines]
        first = y + (lines - len(rows)) // 2
        for index, text in enumerate(rows):
            put(screen, first + index, x, text, curses.A_BOLD)

    def draw_panel(self, screen, y, x, height, width, panel):
        name, address, item, seen, connected, history = panel
        if height < 3 or width < 12:
            return
        try:
            window = screen.derwin(height, width, y, x)
        except curses.error:
            return

        if not connected:
            frame, place = self.styles["gone"], " parti "
        elif item:
            # The machine's name comes first: the item gets what is left.
            room = width - len(f" {name} ") - len(f" {seen}/{len(ITEMS)}  ") - 4
            if len(item) > room:
                item = item[: max(0, room - 1)] + "…"
            frame, place = 0, f" {seen}/{len(ITEMS)} {item} "
        else:
            frame, place = 0, f" {seen}/{len(ITEMS)} "
        window.attron(frame)
        window.box()
        window.attroff(frame)
        put(window, 0, width - len(place) - 1, place, frame)
        put(window, 0, 1, f" {name} "[: max(0, width - len(place) - 3)], frame | self.styles["title"])
        if address != name:
            put(window, height - 1, 2, f" {address} "[: width - 4], self.styles["gone"])

        for line, (kind, command) in enumerate(history[-(height - 2):], 1):
            style = self.styles[kind] if connected else self.styles["gone"]
            put(window, line, 1, command[: width - 2], style)

    # -- One thread per client

    def handle_client(self, player):
        lines = player.connection.makefile("r", encoding="utf-8", errors="replace")
        self.identify(player)
        try:
            player.send(f"BIENVENUE {player.name}")
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                reply = self.answer(player, line)
                self.record(player, line, reply)
                player.send(*reply)
                if reply == ["OK au revoir"]:
                    return
        except OSError:
            pass
        finally:
            player.connected = False
            with self.lock:
                if player in self.players:
                    self.players.remove(player)
            self.log(f"Déconnexion de {player.name}")
            player.connection.close()

    def identify(self, player):
        """Names the player after their machine, numbered if it already plays."""
        machine = machine_name(player.address[0])
        with self.lock:
            taken = {p.name for p in self.players}
            name, count = machine, 1
            while name in taken:
                count += 1
                name = f"{machine} ({count})"
            player.name = name
            self.players.append(player)
        with self.journal_lock:
            # A machine that reconnects gets its panel back.
            self.panels[name] = player
        self.log(f"Connexion de {name}")

    # -- The protocol: a command in, the lines of its reply out

    def answer(self, player, line):
        command, _, argument = line.partition(" ")
        command, argument = normalize(command), argument.strip().upper()

        if command == "suivant":
            return self.next_item(player)
        if command == "vote":
            return self.vote(player, argument)
        if command == "aide":
            head = f"OK {plural(len(COMMANDS), 'commande')}"
            if player.item:
                head += f" ({player.item} : à classer avec VOTE)"
            return [head] + [f"{c:<10} {what}" for c, what in COMMANDS]
        if command == "quitter":
            return ["OK au revoir"]
        return ["ERREUR commande inconnue (AIDE pour la liste)"]

    def next_item(self, player):
        if player.seen == len(player.items):
            player.item = None
            return ["ERREUR plus d'élément à classer"]
        with self.journal_lock:  # the console shows it
            player.item = player.items[player.seen]
            player.seen += 1
        return [f"OK {player.item} : à classer avec VOTE"]

    def vote(self, player, tier):
        if not tier:
            return [f"ERREUR voter quoi ? {TIER_CHOICES}"]
        if tier not in TIERS:
            return [f"ERREUR tier inconnu : {TIER_CHOICES}"]
        if not player.item:
            return ["ERREUR aucun élément : SUIVANT d'abord"]
        # One vote per machine: « mac-12 (2) » votes as « mac-12 ».
        machine = player.name.split(" (")[0]
        with self.lock:
            self.votes.setdefault(player.item, {})[machine] = tier
        if player.seen == len(player.items):
            return ["OK vote enregistré : c'était le dernier élément"]
        return ["OK vote enregistré : SUIVANT pour continuer"]


if __name__ == "__main__":
    port, theme = 12345, DEFAULT_THEME
    for argument in sys.argv[1:]:
        if argument.isdigit():
            port = int(argument)
        elif argument in THEMES:
            theme = argument
        elif argument != "--log":
            sys.exit(f"Argument inconnu : {argument}. Thèmes : {', '.join(THEMES)}.")
    ITEMS = THEMES[theme]
    grid = "--log" not in sys.argv and sys.stdout.isatty()
    locale.setlocale(locale.LC_ALL, "")  # so that curses writes the accents
    server = TierListServer("0.0.0.0", port, grid)
    try:
        server.start()
    except KeyboardInterrupt:
        pass
    # The grid is gone with curses: the tier list stays in the terminal.
    for tier, items in server.results():
        print(f"{tier}  {', '.join(items)}")

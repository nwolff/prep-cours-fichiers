#!/usr/bin/env python3
"""
A text adventure that the whole class plays at once, over nc.

    python3 netcat-game.py [port] [--log]   # default port 12345
    nc <address> 12345                      # on each student's machine

The commands are the server's protocol. `aide` lists the general ones
(directions, regarder, qui, quitter); the actions that solve the game are
only hinted at by the room descriptions, everything else gets « Commande
inconnue. ».

Solution: `sud`, `caresser chien`, `prendre clé` (the key on its
collar), `nord`, `nord`, `ouvrir cadenas`, `ouvrir frigo`. Every action names
its object: a bare `caresser`, `prendre` or `ouvrir` only gets « Caresser
quoi ? », « Prendre quoi ? », « Ouvrir quoi ? », and the next line can then
be the noun alone: `caresser`, then `chien`. Players don't see each other in
the rooms, it confused them while they played. Each player who reaches the
paradis is announced to everyone with their position (the server relays the
news, the clients never connect to each other), then the server closes their
connection.

Players go by their machine's name: names typed by students came out improper
on the projected console. The school's DNS has no names for the machines, so
the server asks each Mac for its own name over Bonjour (`dig -p 5353 @<ip> -x
<ip>`). A Mac only answers on its own network: when it doesn't, the player goes
by their IP address. Two connections from the same machine become « mac-12 »
and « mac-12 (2) ».

The server console is meant to be projected. It shows one panel per player, in
a grid laid out for a class of about twelve (4 × 3): the commands they type
(red when unknown), the room they are in and their IP address. With
--log, or when the output isn't a terminal, it prints a plain log instead:
every connection and every command received. Ctrl+C stops the server.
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

ROOMS = {
    "salon": {
        "description": (
            "Vous êtes dans le salon. Il y a une porte au nord et une porte au sud."
        ),
        "exits": {"nord": "cuisine", "sud": "jardin"},
    },
    "cuisine": {
        "description": (
            "Vous êtes dans la cuisine. Il y a un frigo, fermé par un cadenas, "
            "et une porte au sud."
        ),
        "description_unlocked": (
            "Vous êtes dans la cuisine. Il y a un frigo, dont le cadenas pend, ouvert, "
            "et une porte au sud."
        ),
        "exits": {"sud": "salon"},
    },
    "jardin": {
        "description": (
            "Vous êtes dans le jardin. Un chien vous regarde en remuant la queue. "
            "Il y a une porte au nord."
        ),
        "exits": {"nord": "salon"},
    },
}

PARADISE = "Vous êtes au paradis. Cocas et tacos infinis !"

HELP = """Commandes :
  nord (n), sud (s)    se déplacer
  regarder             décrire la pièce à nouveau
  qui                  lister les joueurs connectés
  aide                 afficher cette aide
  quitter              se déconnecter
D'autres actions existent : les descriptions des pièces les suggèrent."""

SHORTCUTS = {"n": "nord", "s": "sud"}

DIRECTIONS = ("nord", "sud")

UNKNOWN ="Commande inconnue. (« aide » pour la liste des commandes)"

# The grid: 4 × 3 panels for the usual class of twelve, more when needed.
GRID_COLUMNS = 4
GRID_ROWS = 3
EVENT_LINES = 3  # connections and arrivals, under the grid
HISTORY = 50  # commands kept per player
LOOKUP_SECONDS = 1  # past this, a player goes by their IP address
BONJOUR_PORT = 5353
PTR = 12  # the DNS record type that gives a name for an address


def normalize(text):
    """Lowercase and without accents, so that « clé » and « cle » both match."""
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
        self.name = None  # the machine's name, see GameServer.identify
        self.room = "salon"
        self.dog_is_friendly = False
        self.has_key = False
        self.padlock_is_open = False
        self.question = None  # "caresser", "prendre" or "ouvrir" after « … quoi ? »
        self.connected = True
        self.position = None  # rank of arrival in the paradis
        self.history = collections.deque(maxlen=HISTORY)  # [kind, command], for the grid
        self.send_lock = threading.Lock()

    def mark(self, kind):
        """Colors the last command in the grid, "unknown" in red."""
        if self.history:
            self.history[-1][0] = kind

    def send(self, text):
        # Other players' threads send to this one too (arrivals in the paradis).
        with self.send_lock:
            try:
                self.connection.sendall((text + "\n").encode())
            except OSError:
                pass


class GameServer:
    def __init__(self, host, port, grid):
        self.host = host
        self.port = port
        self.grid = grid
        self.players = []
        self.winners = []
        self.lock = threading.Lock()
        # What the console shows, behind its own lock so that drawing never
        # waits on the game.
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

    # -- What the console shows

    def log(self, text):
        """An event outside the players' commands: connections, arrivals."""
        with self.journal_lock:
            self.events.append(text)
        if not self.grid:
            print(text)

    def record(self, player, command):
        with self.journal_lock:
            player.history.append(["command", command])
        if not self.grid:
            print(f"[{player.name}] {command}")

    def show_grid(self, screen):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        if curses.has_colors():
            curses.use_default_colors()
            for pair, color in enumerate((curses.COLOR_RED, curses.COLOR_GREEN), 1):
                curses.init_pair(pair, color, -1)
            self.styles.update(
                unknown=curses.color_pair(1),
                paradise=curses.color_pair(2) | curses.A_BOLD,
            )
        self.styles.update(gone=curses.A_DIM, title=curses.A_BOLD, header=curses.A_REVERSE)
        screen.timeout(250)  # redraw four times a second, and on a resize
        while True:
            self.draw(screen)
            screen.getch()

    def draw(self, screen):
        with self.journal_lock:
            panels = [
                (p.name, p.address[0], p.room, p.has_key, p.connected, p.position, list(p.history))
                for p in self.panels.values()
            ]
            events = list(self.events)
        connected = sum(1 for panel in panels if panel[4])
        arrived = sum(1 for panel in panels if panel[5])

        screen.erase()
        height, width = screen.getmaxyx()

        status = f"{connected} connecté{'s' if connected > 1 else ''} · {arrived} au paradis · Ctrl+C pour arrêter "
        put(screen, 0, 0, " " * width, self.styles["header"])
        put(screen, 0, 1, self.how_to_connect, self.styles["header"] | curses.A_BOLD)
        put(screen, 0, max(len(self.how_to_connect) + 3, width - len(status)), status, self.styles["header"])

        grid_height = height - 1 - EVENT_LINES
        if not panels:
            put(screen, 1 + grid_height // 2, max(0, (width - 26) // 2), "En attente des joueurs...")
        else:
            columns, rows = grid_shape(len(panels))
            cell_width, cell_height = width // columns, grid_height // rows
            for index, panel in enumerate(panels):
                row, column = divmod(index, columns)
                self.draw_panel(screen, 1 + row * cell_height, column * cell_width, cell_height, cell_width, panel)

        for index, event in enumerate(events):
            put(screen, height - EVENT_LINES + index, 1, event, self.styles["gone"])
        screen.refresh()

    def draw_panel(self, screen, y, x, height, width, panel):
        name, address, room, has_key, connected, position, history = panel
        if height < 3 or width < 12:
            return
        try:
            window = screen.derwin(height, width, y, x)
        except curses.error:
            return

        if position:
            frame, place = self.styles["paradise"], f" paradis #{position} "
        elif not connected:
            frame, place = self.styles["gone"], " parti "
        else:
            frame, place = 0, f" {room}{' · clé' if has_key else ''} "
        window.attron(frame)
        window.box()
        window.attroff(frame)
        put(window, 0, width - len(place) - 1, place, frame)
        put(window, 0, 1, f" {name} "[: max(0, width - len(place) - 3)], frame | self.styles["title"])
        if address != name:
            put(window, height - 1, 2, f" {address} "[: width - 4], self.styles["gone"])

        for line, (kind, command) in enumerate(history[-(height - 2):], 1):
            style = self.styles[kind] if connected or position else self.styles["gone"]
            put(window, line, 1, command[: width - 2], style)

    # -- Messages to several players

    def tell_everyone(self, text):
        with self.lock:
            players = list(self.players)
        for p in players:
            p.send(text)

    # -- One thread per client

    def handle_client(self, player):
        lines = player.connection.makefile("r", encoding="utf-8", errors="replace")
        player.send("Bienvenue dans le jeu d'aventure !")
        self.identify(player)
        try:
            player.send(f"Vous jouez en tant que {player.name}. (« aide » pour la liste des commandes)")
            self.describe(player)
            self.play(player, lines)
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

    def play(self, player, lines):
        for line in lines:
            line = line.strip()
            if not line:
                continue
            self.record(player, line)

            # A « … quoi ? » only waits for the very next line.
            question, player.question = player.question, None

            verb, _, rest = line.partition(" ")
            verb = normalize(verb)
            verb = SHORTCUTS.get(verb, verb)

            if verb in ("aide", "help", "?"):
                player.send(HELP)
            elif verb == "quitter":
                player.send("Au revoir !")
                return
            elif verb in ("regarder", "regarde"):
                self.describe(player)
            elif verb == "qui":
                with self.lock:
                    names = ", ".join(p.name for p in self.players)
                player.send(f"Joueurs connectés : {names}")
            elif verb in ROOMS[player.room]["exits"]:
                self.move(player, verb)
            elif verb in DIRECTIONS:
                # A direction is always a command, even where no door leads.
                player.send(f"Pas de porte au {verb}.")
            elif verb.startswith("caress"):
                self.pet(player, normalize(rest))
            elif verb.startswith("pren"):
                self.take(player, normalize(rest))
            elif verb.startswith("ouvr"):
                if self.open(player, normalize(rest)):
                    return
            elif question:
                # The answer to « Caresser quoi ? »: the noun alone, « chien ».
                if self.answer(player, question, normalize(line)):
                    return
            else:
                player.mark("unknown")
                player.send(UNKNOWN)

    # -- Actions

    def describe(self, player):
        room = ROOMS[player.room]
        if player.padlock_is_open and "description_unlocked" in room:
            player.send(room["description_unlocked"])
        else:
            player.send(room["description"])

    def move(self, player, direction):
        player.room = ROOMS[player.room]["exits"][direction]
        self.describe(player)

    def answer(self, player, question, target):
        """Returns True when the player has reached the paradis."""
        if question == "caresser":
            self.pet(player, target)
        elif question == "prendre":
            self.take(player, target)
        else:
            return self.open(player, target)
        return False

    def pet(self, player, target):
        if player.room != "jardin":
            player.send("Il n'y a rien à caresser ici.")
        elif "chien" not in target:
            player.question = "caresser"
            player.send("Caresser quoi ?")
        elif player.has_key:
            player.send("WOOF! Le chien vous lèche la main.")
        else:
            player.dog_is_friendly = True
            player.send("WOOF! Le chien se roule par terre. Une petite clé brille à son collier.")

    def take(self, player, target):
        if player.room != "jardin" or player.has_key:
            player.send("Il n'y a rien à prendre ici.")
        elif "cle" not in target:  # normalized: « clé », « cle », « clef »
            player.question = "prendre"
            player.send("Prendre quoi ?")
        elif not player.dog_is_friendly:
            player.send("Le chien grogne. Il ne vous connaît pas encore.")
        else:
            player.has_key = True
            player.send("Vous prenez la petite clé. Le chien remue la queue.")

    def open(self, player, target):
        """Returns True when the player has reached the paradis."""
        if player.room != "cuisine":
            player.send("Il n'y a rien à ouvrir ici.")
        elif "cadenas" in target:
            self.open_padlock(player)
        elif "frigo" in target:
            return self.open_fridge(player)
        else:
            player.question = "ouvrir"
            player.send("Ouvrir quoi ?")
        return False

    def open_padlock(self, player):
        if player.padlock_is_open:
            player.send("Le cadenas est déjà ouvert.")
        elif not player.has_key:
            player.send("Le cadenas tient bon. Il faudrait une clé.")
        else:
            player.padlock_is_open = True
            player.send("La clé tourne dans le cadenas. Le cadenas s'ouvre.")

    def open_fridge(self, player):
        if not player.padlock_is_open:
            player.send("Le frigo ne s'ouvre pas : le cadenas est fermé.")
            return False

        with self.lock:
            self.winners.append(player.name)
            position = len(self.winners)
        player.position = position
        player.room = "paradis"
        player.send("Le frigo s'ouvre sur une lumière aveuglante...")
        player.send(PARADISE)
        self.tell_everyone(f"*** {player.name} a trouvé le paradis, en position {position} ! ***")
        self.log(f"*** {player.name} : position {position}")
        return True


if __name__ == "__main__":
    arguments = [a for a in sys.argv[1:] if not a.startswith("--")]
    port = int(arguments[0]) if arguments else 12345
    grid = "--log" not in sys.argv and sys.stdout.isatty()
    locale.setlocale(locale.LC_ALL, "")  # so that curses writes the accents
    server = GameServer("0.0.0.0", port, grid)
    try:
        server.start()
    except KeyboardInterrupt:
        pass
    # The grid is gone with curses: the ranking stays in the terminal.
    if server.winners:
        print("Paradis : " + ", ".join(f"{i}. {name}" for i, name in enumerate(server.winners, 1)))

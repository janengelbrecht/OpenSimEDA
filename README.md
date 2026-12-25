# OpenSimEDA

**Tegn et elektronisk kredsløb, simulér det, og mål på det, mens det kører.**

OpenSimEDA er et skrivebordsprogram til diagramtegning og kredsløbssimulering. Det er skrevet i Python med PySide6 (Qt 6) og regner med [ngspice](https://ngspice.sourceforge.io/). Programmet samler tre ting, man ellers skal hente i hvert sit program: interaktive instrumenter og knapper som i Multisim, hurtig kurvevisning som i LTspice og blandet analog/digital simulering med egen kode som i QSPICE.

![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue) ![Licens: AGPL v3](https://img.shields.io/badge/Licens-AGPL%20v3-green) ![Platform: Windows](https://img.shields.io/badge/Platform-Windows-lightgrey)

> Programmets menuer og hjælp er på engelsk. Denne manual er på dansk og bruger de engelske menunavne, så de er lette at finde.

---

## Indhold

**Kom i gang**
- [Hvad kan programmet?](#hvad-kan-programmet)
- [Installation](#installation)
- [Dit første kredsløb](#dit-første-kredsløb)

**Manual**
1. [Vinduet](#1-vinduet)
2. [Tegn diagrammet](#2-tegn-diagrammet)
3. [Værdier og enheder](#3-værdier-og-enheder)
4. [Komponenter](#4-komponenter)
5. [Modeller og bibliotek](#5-modeller-og-bibliotek)
6. [Simulering](#6-simulering)
7. [Direktiver](#7-direktiver)
8. [Grafen](#8-grafen)
9. [Virtuelle instrumenter](#9-virtuelle-instrumenter)
10. [Interaktive og termiske dele](#10-interaktive-og-termiske-dele)
11. [Ark, blokke og låse](#11-ark-blokke-og-låse)
12. [Kodeblokke](#12-kodeblokke)
13. [Python-scripts](#13-python-scripts)
14. [Find komponentværdier](#14-find-komponentværdier)
15. [Fejlfinding i kredsløbet](#15-fejlfinding-i-kredsløbet)
16. [Filer, import og eksport](#16-filer-import-og-eksport)
17. [Rapport, stykliste og printplade](#17-rapport-stykliste-og-printplade)
18. [Kommandolinje](#18-kommandolinje)
19. [Styring fra andre programmer](#19-styring-fra-andre-programmer)
20. [Indstillinger og brugerdata](#20-indstillinger-og-brugerdata)
21. [Sikkerhed](#21-sikkerhed)

**Opslag**
- [Alle genvejstaster](#alle-genvejstaster)
- [Problemer og løsninger](#problemer-og-løsninger)
- [Kendte begrænsninger](#kendte-begrænsninger)
- [For udviklere](#for-udviklere)
- [Licens](#licens)

---

## Hvad kan programmet?

| Område | Indhold |
|---|---|
| **Diagram** | Ledninger, der selv finder vej uden om delene, busser, flere ark og blokke, ubegrænset fortryd, redigering direkte på arket |
| **Simulering** | Transient, AC, DC, arbejdspunkt, støj, poler og nulpunkter, følsomhed, overføringsfunktion, parametersweep, Monte Carlo, worst case, Fourier og frekvensrespons i tidsdomænet |
| **Realtid** | Drej på potentiometre og tryk på kontakter, mens kredsløbet kører |
| **Instrumenter** | Oscilloskop, funktionsgenerator, multimeter, wattmeter, frekvenstæller, Bode-plotter, spektrum- og forvrængningsanalysator, logikanalysator, ordgenerator, IV-analysator, netværksanalysator, logikkonverter og FRA |
| **Bibliotek** | 71 indbyggede symboler, import af egne modeller og modeller lavet ud fra databladstal |
| **Kode i kredsløbet** | Blokke skrevet i Python, C, C++, Verilog og Verilog-A |
| **Filformater** | SPICE, LTspice, QSPICE, KiCad, Qucs-S, Micro-Cap og Multisim |
| **Automatisering** | Python-konsol, optimering, kommandolinje uden vindue og styring fra andre programmer |
| **Produktion** | Stykliste til Excel, netliste til printprogrammer, rapport som PDF eller HTML |

---

## Installation

### Krav

- **Windows 10 eller 11, 64 bit.** ngspice følger med til Windows. Programmet er udviklet og testet på Windows 11.
- **Python 3.11 eller nyere, 64 bit.** Koden er skrevet til 3.11 og frem, men testene er kun kørt på Python 3.15.
- Ca. 1 GB ledig plads til programmet og Python-pakkerne.
- Et grafikkort med OpenGL er en fordel, men ikke et krav. Indbygget Intel-grafik er nok.

### Windows, trin for trin

**1. Installér Python** fra [python.org](https://www.python.org/downloads/). Sæt flueben ved *Add python.exe to PATH*.

**2. Hent projektet.** Tryk på **Code → Download ZIP** her på siden, og pak filen ud i en mappe med en kort sti, for eksempel på skrivebordet. Du kan også bruge `git clone`.

**3. Åbn PowerShell i mappen**, og lav et separat Python-miljø:

```powershell
python -m venv .venv
```

**4. Installér pakkerne:**

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

**5. Start programmet:**

```powershell
.\.venv\Scripts\python.exe main.py
```

Du kan åbne en fil med det samme ved at skrive den bagefter:

```powershell
.\.venv\Scripts\python.exe main.py examples\opensimeda\01_rc_lowpass.osim
```

> **Flytter du mappen til en anden maskine,** så lav `.venv` forfra. Den er bundet til den Python, den blev lavet med.

### Bærbar udgave

Denne kommando laver en mappe med programmet og dets egen Python. Den kan køre fra et USB-stik på en anden Windows-maskine uden installation og fylder ca. 445 MB.

```powershell
.\.venv\Scripts\python.exe -m tools.build_portable C:\Temp\OpenSimEDA-Portable
```

### EXE-fil

Denne kommando laver `dist/OpenSimEDA/OpenSimEDA.exe`, som kører uden Python. Det tager 3-4 minutter og kræver `python -m pip install pyinstaller`.

```powershell
python -m PyInstaller --noconfirm tools/opensimeda.spec
```

EXE-filen skal blive sammen med mappen `_internal`. `OpenSimEDA-cli.exe` er til terminalen, fx `OpenSimEDA-cli.exe -b kredsløb.cir`.

### Linux

Programmet er skrevet, så det kan bruge systemets egen `libngspice`, men det er **ikke afprøvet**. Installér ngspice som delt bibliotek med distributionens pakkesystem, og følg trinnene ovenfor med `.venv/bin/python`. Findes biblioteket ikke af sig selv, så angiv stien i miljøvariablen `NGSPICE_LIBRARY`.

### Valgfrit: compilere til kodeblokke

Python- og Verilog-blokke virker uden videre. De andre sprog kræver en compiler:

| Sprog | Installation |
|---|---|
| C og C++ | `.\.venv\Scripts\python.exe -m pip install ziglang` |
| Verilog-A | Pak OpenVAF-Reloaded ud i `OpenSimEDA\tools\openvaf` i din brugermappe, eller læg den i PATH. Installér også `ziglang`, hvis der ikke er en linker på maskinen |

Den allerførste oversættelse med Zig kan tage flere minutter. Derefter tager det typisk under et sekund.

---

## Dit første kredsløb

Et RC-lavpasfilter på 1 kHz, fra tomt ark til kurve:

1. Tryk **V**, og klik på arket for at placere en spændingskilde. Placér en modstand med **R** og en kondensator med **C**. Mellemrum drejer delen, før du klikker.
2. Tryk **G**, og placér stel. **Alle kredsløb skal have et stel.**
3. Tryk **W**, og træk ledninger: kilde → modstand → kondensator → stel, og kildens minus til stel.
4. Tryk **N**, skriv `out`, og sæt navnet på ledningen mellem modstand og kondensator.
5. Dobbeltklik på værdierne, og ret dem:
   - Kilden: `DC 0 AC 1 SINE(0 1 1k)`
   - Modstanden: `1k`
   - Kondensatoren: `159n`
6. Tryk **F4**, vælg *Transient*, sæt *Stop time* til `5m`, og tryk OK.
7. Tryk **F5**. Klik på en ledning for at se spændingen eller på en del for at se strømmen.
8. Tryk **F4** igen, vælg *AC sweep* fra `10` til `100k`, og tryk **F5**. Skriv `db(V(out))` over grafen. Kurven er faldet 3 dB ved 1 kHz.

Færdige kredsløb ligger under **File → Open Example**. Tryk **F1** med musen over en del, et direktiv eller et instrument for at læse om det.

---

# Manual

## 1. Vinduet

Diagrammet er i midten med en fane for hvert ark. Rundt om ligger paneler, der kan flyttes, stables, lukkes og trækkes ud som egne vinduer:

| Panel | Bruges til |
|---|---|
| **Library** | Find og placér komponenter. Søg øverst, og træk delen ind på arket |
| **Project** | Projektets ark og dele |
| **Properties** | Værdi, tolerance, parametre og SPICE-model for det, der er markeret |
| **Simulation Log** | Beskeder fra simulatoren, måleresultater, fejl og advarsler |
| **Waveforms** | Grafen |
| **Python** | Scripts og konsol |

Panelerne tændes og slukkes i menuen **View**. **View → Reset Layout** lægger alt på plads igen. Samme sted skifter du mellem **Dark Mode** og **Light Mode**.

## 2. Tegn diagrammet

### Placér og forbind

- Træk en del fra **Library**, eller brug tasterne **R C L D Q V I G**.
- **W** tegner en ledning. Du kan også trække direkte fra et ben.
- Ledninger lægges vinkelret og går uden om andre dele. Hold **Ctrl** for en skrå ledning.
- En prik viser, at ledninger er forbundet. **Ledninger, der blot krydser hinanden, er ikke forbundet.**
- **Esc** afbryder et værktøj. **Enter** afslutter en ledning.

### Flyt og ret

- Træk en del for at flytte den. Ledningerne følger med.
- Hold **Alt** under trækket, eller tryk **M**, for at rive delen løs fra ledningerne.
- **Ctrl+R** drejer, og **E** spejler.
- Piletasterne flytter det markerede ét gitterfelt.
- Dobbeltklik på en tekst, eller tryk **F2**, for at rette den på arket. Direktiver får farver og autofuldførelse.
- **Ctrl+Z** og **Ctrl+Y** fortryder og gentager uden begrænsning.

### Navne på net

Tryk **N** for at navngive et net. To net med samme navn på samme ark er forbundet, også uden en ledning imellem. Sæt flueben ved **Connects on all sheets**, hvis navnet skal gælde på alle ark; så begynder det med `$G_`. Det er praktisk til forsyninger.

**H** fremhæver nettet under musen på hele arket.

### Busser

En bus er én tyk streg, der står for mange net:

1. Tryk **B**, og tegn bussen.
2. Giv den et navn med **N**, for eksempel `DATA[0..7]`.
3. En almindelig ledning med navnet `DATA3` hører nu til bussen.
4. **Place → Open Pins to Bus…** navngiver de frie ben på de markerede dele ud fra bussen.

### Tekster og direktiver

**T** placerer tekst. En linje, der begynder med punktum, er et [direktiv](#7-direktiver) til simulatoren. Alt andet er en kommentar.

Højreklik på en del, og brug **Show on Sheet** for at vælge, hvad der skrives ved siden af den.

### Se på arket

| Handling | Sådan |
|---|---|
| Zoom | Musehjul, eller **Ctrl +** og **Ctrl −** |
| Flyt udsnittet | Træk med midterste museknap. Shift + musehjul flytter vandret |
| Vis alt | **F** |
| Zoom til et område | **Z**, og træk en boks |
| Gitter | **View → Grid** (5, 10, 20 eller 50) og **Snap to Grid** |

## 3. Værdier og enheder

| Endelse | Betyder | | Endelse | Betyder |
|---|---|---|---|---|
| `T` | 10¹² | | `m` | 10⁻³ |
| `G` | 10⁹ | | `u` | 10⁻⁶ |
| `Meg` | 10⁶ | | `n` | 10⁻⁹ |
| `k` | 10³ | | `p` | 10⁻¹² |
| | | | `f` | 10⁻¹⁵ |

> **To klassiske fælder.** SPICE skelner ikke mellem store og små bogstaver.
> - `1M` er én **milli**ohm. Skriv `1Meg` for én megaohm.
> - `1F` er én **femto**farad. Skriv `1` for én farad.

Decimaltegnet er altid et punktum. `4k7` på en modstand, kondensator, spole eller kilde læses som `4.7k`.

Udtryk skrives i krøllede parenteser: `{2*R}`. Navnene defineres med [`.param`](#parametre-modeller-og-filer).

### Kilder

| Form | Betydning |
|---|---|
| `DC 5` | Jævnspænding eller jævnstrøm |
| `AC 1` | Signal til AC-analysen |
| `SINE(offset amplitude frekvens)` | Sinus |
| `PULSE(lav høj forsinkelse stige falde bredde periode)` | Puls eller firkant |
| `PWL(t1 v1 t2 v2 ...)` | Rette linjer mellem punkter |
| `EXP(...)`, `SFFM(...)` | Eksponentiel puls og frekvensmodulation |
| `wavefile="lyd.wav" chan=0` | Signal fra en lydfil |

De kan kombineres: `DC 0 AC 1 SINE(0 1 1k)`.

## 4. Komponenter

### Indbyggede symboler

| Kategori | Dele |
|---|---|
| **Passive** | Modstand, kondensator, spole |
| **Diodes** | Diode, zener, schottky, varicap |
| **Transistors** | NPN, PNP, JFET (N og P), MOSFET (N og P) med tre eller fire ben |
| **Sources** | Stel, spændingskilde, strømkilde, kilder med formel, og de fire styrede kilder (VCVS, VCCS, CCCS, CCVS) |
| **Amplifiers** | Simpel operationsforstærker på 1 MHz |
| **Digital** | Buffer, inverter, AND, NAND, OR, NOR, XOR, XNOR, D-flipflop med og uden set/reset, bro fra analog til digital og tilbage |
| **Interactive** | Kontakt, trykknap, omskifter, potentiometer, sikring, LED, 7-segment-display |
| **Instruments** | Se [virtuelle instrumenter](#9-virtuelle-instrumenter) |
| **Thermal** | Power-MOSFET og modstand, der bliver varme, og en køleplade |
| **Custom models** | Tomme symboler med 2-6 ben til dine egne modeller |

Nyttige detaljer:

- **Transformer:** tegn to spoler, og skriv direktivet `K1 L1 L2 0.98`.
- **Tab i kondensator og spole:** parameteren `Rser`.
- **Startspænding:** parameteren `ic` sammen med `uic` i `.tran`.
- **Kilde med formel:** `V=V(a)*V(b)` eller `I=V(a)/1k`. Du kan bruge `time`, `sin`, `exp`, `if`, `limit` og mange andre funktioner.
- **Digitale net** får automatisk en bro, når de rører analoge dele. En logisk ettal er da 3,3 V. Brug `adc_bridge` og `dac_bridge`, hvis du vil bestemme niveauerne.

### Standardbiblioteket

Programmet har 71 indbyggede symboler med enkle standardmodeller: modstand, kondensator, spole, dioder, transistorer, operationsforstærker, logik, kilder og instrumenter.

**Navngivne komponenter som BC547 eller LM358 følger ikke med her**, fordi mange modeller har forbeholdte rettigheder. Du kan selv få dem ind på tre måder:

- Træk en modelfil (`.lib`, `.mod`, `.sub` eller `.cir`) ind på arket, fx fra producentens hjemmeside.
- **Models → Online Library…** henter en samling fra GitHub.
- **Models → Index Model Folder…** gør en mappe med modelfiler søgbar.

Har du en `library/`-mappe med modeller i programmets eget format, så læg den ved siden af `main.py`. Dens dele vises i panelet **Library**.

Når du placerer en del, bliver dens model gemt i projektet. Projektet virker derfor også på en maskine uden modelfilen.

**Help → Open Test Circuit** åbner et lille kredsløb, der viser, hvad den markerede del gør.

### Egenskaber

Markér en del, og se panelet **Properties**. Her kan du ændre reference, værdi, tolerance og parametre. Fjernes fluebenet ved **Simulate**, bliver delen stående på arket, men tages ikke med i simuleringen. **Tolerance**, for eksempel `5%`, bruges af Monte Carlo og worst case.

## 5. Modeller og bibliotek

### Brug en model fra en producent

Der er tre måder:

1. **Træk filen ind på arket** (`.lib`, `.mod`, `.sub`, `.cir` og lignende), eller brug **Models → Import Model…**. Programmet læser benene og foreslår et symbol. Du parrer modellens ben med symbolets, og de vises på en tegning.
2. **Sæt teksten ind** i feltet *SPICE model* under Properties. Den skal være en `.model` eller en `.subckt` med `.ends`.
3. **Henvis til filen** med direktivet `.lib` eller `.include`.

Med de to første gemmes modellen i projektet. Sæt flueben ved **Add to my library**, hvis du vil bruge den igen.

Modeller fra LTspice, PSpice og QSPICE oversættes automatisk til ngspice. Kan noget ikke oversættes, står det i loggen. **Krypterede modeller kan ikke bruges.**

### Lav en model fra et datablad

**Models → Make Model…** laver en model ud fra få tal:

| Type | De vigtigste tal |
|---|---|
| Diode | Et eller to punkter på kurven, spærrespænding, kapacitet, recovery-tid |
| Zener, varicap | Zenerspænding ved en strøm; kapacitet ved to spændinger |
| NPN, PNP | hFE, fT, største strøm og spænding, kapaciteter |
| JFET | IDSS, VGS(off), Ciss, Crss |
| MOSFET | VGS(th), RDS(on), VDSS, Ciss, Coss, Crss, Qg |
| Operationsforstærker | Båndbredde, slew rate, forstærkning, offset, udgangens grænser |

Modellen passer i de punkter, du angiver, og er typisk for resten.

### Onlinebibliotek

**Models → Online Library…** henter samlinger af modeller fra offentlige GitHub-arkiver. KiCad-Spice-Library er foreslået. Tryk **Look Up** for at se beskrivelse og licens og **Download** for at hente. Der hentes intet, før du trykker. Bagefter kan du søge i samlingen og placere en model.

### Egen mappe med modeller

**Models → Index Model Folder…** gør en mappe med modelfiler søgbar fra biblioteket.

### Symbol-editor

**Models → New Symbol…** åbner editoren, og **Edit Symbol…** retter den markerede dels symbol.

| Tast | Værktøj |
|---|---|
| **S** | Markér og flyt |
| **L** | Linje; klik for hvert hjørne, og dobbeltklik for at slutte |
| **B** | Rektangel |
| **C** | Cirkel |
| **A** | Bue |
| **T** | Tekst |
| **P** | Ben |

**Load Model…** henter en SPICE-model, og **Draw from Model** tegner et symbol med de rigtige ben. Rækkefølgen af benene skal svare til modellens noder; ret den med **Move Up** og **Move Down**.

## 6. Simulering

### Tre måder at køre på

| Tast | Hvad der sker |
|---|---|
| **F5** Run | Kører analyserne på arket til ende |
| **F6** Real time | Kører uden slutning, så du kan bruge knapper og instrumenter |
| **F7** Pause | Holder pause eller fortsætter |
| **Shift+F5** Stop | Stopper. Resultaterne indtil da beholdes |

### Opsætning med F4

**F4** åbner en formular for hver analyse og skriver direktivet på arket:

| I dialogen | Direktiv | Giver |
|---|---|---|
| Transient | `.tran` | Spænding og strøm mod tid |
| AC sweep | `.ac` | Forstærkning og fase mod frekvens |
| DC sweep | `.dc` | En karakteristik |
| Operating point | `.op` | Spændinger og strømme i hvile |
| Noise | `.noise` | Støj mod frekvens |
| Poles and zeros | `.pz` | Poler og nulpunkter |
| Sensitivity | `.sens` | Hvilken del betyder mest |
| Transfer function | `.tf` | DC-forstærkning, ind- og udgangsmodstand |
| Frequency response in time | `.fra` | Sløjfeforstærkning i switchende kredsløb |
| Parameter, Component, Temperature sweep | `.step` | Samme analyse for flere værdier |
| Monte Carlo | `.mc` | Tilfældig spredning inden for tolerancerne |
| Worst case | `.wc` | Mindste og største værdi inden for tolerancerne |
| Fourier | `.four` | Harmoniske og forvrængning |
| Sound file | `.wave` | Skriver en lydfil |

En ny analyse slår de andre fra ved at gøre dem til kommentarer. Sæt flueben ved **Also run the other analyses on the sheet**, hvis de skal køre alle sammen.

### Realtid

I værktøjslinjen er der to felter:

- **Step:** det største tidsskridt. Det bestemmer opløsningen. Standard er `10u`.
- **Speed:** simulerede sekunder pr. virkeligt sekund. Standard er `0.1`. Vælg et mindre tal til hurtige signaler.

Værdier på modstande, kondensatorer, spoler og kilder kan også ændres i Properties under kørslen. Andre ændringer får virkning ved næste start.

### Aflæs resultater på arket

- Hold musen over en ledning eller en del for at se spænding og strøm.
- **P** er probeværktøjet: klik på det, der skal vises i grafen.
- **O** viser og skjuler arbejdspunktet på arket. Tallene regnes om i baggrunden, når kredsløbet ændres, også før det er kørt.

### Flere kerner

`.step`, `.mc` og `.wc` fordeles på processorens kerner, når det betaler sig. **Simulate → Processor Use…** begrænser, hvor mange der bruges.

## 7. Direktiver

Skriv dem på arket med **T**. I skemaerne betyder `<...>` noget, du udfylder, og `[...]` noget, der kan udelades. Tryk **F1** over et direktiv for hjælp og, for de fleste, et eksempel, der kan åbnes med et klik.

### Analyser

| Direktiv | Skrives |
|---|---|
| `.tran` | `.tran <skridt> <slut> [<start> [<største skridt>]] [uic]` eller kort `.tran 10m` |
| `.ac` | `.ac dec\|oct\|lin <punkter> <fra> <til>` |
| `.dc` | `.dc <kilde> <fra> <til> <skridt> [<kilde 2> <fra> <til> <skridt>]` |
| `.op` | `.op` |
| `.noise` | `.noise V(<ud>) <kilde> dec\|oct\|lin <punkter> <fra> <til>` |
| `.tf` | `.tf V(<ud>) <kilde>` |
| `.sens` | `.sens V(<ud>)` |
| `.pz` | `.pz <ind+> <ind-> <ud+> <ud-> vol\|cur pol\|zer\|pz` |
| `.four` | `.four <frekvens> [<antal>] V(<net>)` |
| `.fra` | `.fra Tstop=<tid> [Tstart=...] [dTmax=...]` |

Godt at vide:

- **`.tran`:** simulatoren vælger selv skridt. Er kurven kantet, så angiv et største skridt.
- **`.ac`:** mindst én kilde skal have en AC-værdi, normalt `AC 1`. Kredsløbet regnes som lineært omkring arbejdspunktet, så intet klipper.
- **`.fra`:** til kredsløb, der switcher, hvor `.ac` ikke virker. Placér en *Frequency response analyser* dér, hvor sløjfen skal brydes. Krydsfrekvens og fasemargin står i loggen.

### Gentagelser

| Direktiv | Skrives |
|---|---|
| `.step` | `.step param <navn> <fra> <til> <skridt>` |
| | `.step param <navn> list <værdi> <værdi> ...` |
| | `.step <del> <fra> <til> <skridt>` og `.step temp ...` |
| `.mc` | `.mc <antal> [gauss\|uniform] [seed=<tal>]` |
| `.wc` | `.wc [<størrelse>]`, for eksempel `.wc V(out)` |
| `.temp` | `.temp <grader>`; standard er 27 °C |

`.mc` og `.wc` er OpenSimEDAs egne. Med *gauss* svarer tolerancen til tre standardafvigelser. `.wc` uden størrelse prøver alle hjørner og kan højst have 8 dele med tolerance.

### Målinger med `.meas`

```spice
.meas tran|ac|dc|noise <navn> MAX|MIN|PP|AVG|RMS|INTEG <udtryk> [FROM=<a>] [TO=<b>]
.meas ... <navn> FIND <udtryk> AT=<x>
.meas ... <navn> WHEN <udtryk>=<værdi> [RISE|FALL|CROSS=<nummer>|LAST]
.meas ... <navn> TRIG <udtryk> VAL=<v> RISE=1 TARG <udtryk> VAL=<v> FALL=1
.meas ... <navn> PARAM <udtryk med andre målinger>
```

Eksempel, der finder grænsefrekvensen i et filter:

```spice
.meas ac fc WHEN vdb(out)=-3.0103
```

Tallene står i loggen. Med `.step` kan de også ses som graf.

### Parametre, modeller og filer

| Direktiv | Skrives |
|---|---|
| `.param` | `.param R=1k C={1/(2*pi*R*1k)}` |
| `.func` | `.func square(x) {x*x}` |
| `.model` | `.model <navn> D\|NPN\|PNP\|NMOS\|PMOS\|NJF\|PJF\|VDMOS\|SW\|... (<parameter>=<værdi> ...)` |
| `.subckt` … `.ends` | `.subckt <navn> <node> <node> ... [<parameter>=<standard> ...]` |
| `.include` | `.include <fil>` |
| `.lib` | `.lib <fil> [<afsnit>]` |
| `.global` | `.global <net> ...` |

### Start, hukommelse og indstillinger

| Direktiv | Skrives | Bruges til |
|---|---|---|
| `.ic` | `.ic V(<net>)=<værdi> ...` | Tvinger startspændinger; får oscillatorer i gang |
| `.nodeset` | `.nodeset V(<net>)=<værdi> ...` | Et gæt, der hjælper simulatoren |
| `.save` | `.save V(<net>) I(<del>) ...` | Gemmer kun det nævnte; sparer tid og hukommelse |
| `.wave` | `.wave <fil.wav> <bits> <prøver/s> V(<net>)` | Skriver en lydfil; 1 V er fuld styrke |
| `.options` | `.options <navn>=<værdi> ...` | Simulatorens indstillinger |

| Indstilling | Normalt | Betydning |
|---|---|---|
| `reltol` | 0.001 | Relativ nøjagtighed. Mindre er langsommere |
| `abstol` | 1p | Mindste strøm, der tæller |
| `vntol` | 1u | Mindste spænding, der tæller |
| `method` | trap | `gear` dæmper falsk ringning |
| `gmin` | 1p | Ledningsevne over halvlederovergange |
| `rshunt`, `cshunt` | ingen | Fra hvert net til stel; hjælper svævende net |

## 8. Grafen

### Vis kurver

Klik på en ledning eller en del, eller skriv et udtryk i feltet over grafen:

```text
V(out)
V(out)*I(R1)
db(V(out)/V(in))
ph(V(out))
avg(V(out))
d(V(out))
```

Signaler med forskellige enheder får hvert sit felt med fælles x-akse. Fjern fluebenet ved en kurve for at skjule den, og tryk **Delete** for at fjerne den. Er der flere analyser, vælger du mellem dem over grafen.

### Funktioner

| Gruppe | Navne |
|---|---|
| Komplekse tal | `mag` `db` `ph` `phase` `re` `im` `conj` |
| Hele kurven | `avg` `rms` `pp` `d` (differentieret) `integ` (integreret) |
| Matematik | `abs` `sqrt` `pow` `exp` `ln` `log` `log10` `hypot` `sgn` |
| Trigonometri | `sin` `cos` `tan` `asin` `acos` `atan` `atan2` `sinh` `cosh` `tanh` |
| Grænser og valg | `min` `max` `limit` `if` `u` `uramp` |
| Afrunding | `int` `round` `floor` `ceil` |
| Digitalt | `dig` |

### Visninger

- **Waveform:** almindelig kurve.
- **Spectrum (FFT):** frekvensindhold med vinduet *Hann*, *Blackman-Harris*, *Flat top* eller *Rectangular*.
- **Nyquist:** til AC-resultater.

### Betjening

| Handling | Sådan |
|---|---|
| To cursorer med forskel | **C** |
| Zoom til område | **Z** eller **Zoom Area** |
| Vis alt | **F** eller **Fit** |
| Fjern alle kurver | **Clear** |
| Gem billede eller tal | **Export** |

### Gem og åbn

- **Export → Picture:** PNG, BMP, SVG eller PDF.
- **Export → Data (CSV):** alle beregnede punkter, med decimalkomma eller decimalpunktum.
- **Edit → Copy Picture:** kopierer til udklipsholderen.
- **File → Save Results… / Open Results…:** `.raw`-filer; `.qraw` fra QSPICE kan også åbnes.
- **File → Open/Save Plot Settings…:** `.plt`-filer fra LTspice.

## 9. Virtuelle instrumenter

Placér et instrument fra *Instruments* i biblioteket, forbind det, og **dobbeltklik** for at åbne frontpanelet. De fleste viser signaler, mens kredsløbet kører, så tryk **F6**. I stedet for at tegne ledninger kan du trække en probe fra panelet hen på en ledning.

Indstillingerne gemmes i projektet. **Save CSV…** gemmer det, der er på skærmen. Instrumenter virker kun på det øverste ark.

### Oscilloskop, 2 og 4 kanaler

- **Tidsbase og position** og for hver kanal V/div, offset og kobling (**DC**, **AC**, **GND**).
- **Trigger:** kilde, niveau, stigende eller faldende flanke, og *Edge* eller *Pulse* (længere eller kortere end en tid).
- **Auto** viser også signaler uden trigger, og **Normal** venter på en.
- **Single** venter på næste trigger, viser den og stopper.
- **Cursors** måler tid og spænding. **XY (A, B)** viser B mod A.
- Måler selv Vpp, max, min, middel, RMS, AC RMS, frekvens, duty cycle og stigetid.

### Funktionsgenerator

Sinus, firkant, trekant og savtak. Frekvens, amplitude, offset og duty cycle kan ændres, mens kredsløbet kører. Amplituden er spidsværdien: signalet svinger så langt over og under offset.

### Multimeter

Måler **V**, **A**, **Ohm** og **dB**. *DC* er middelværdien, og *AC* er RMS uden middelværdien. Referencen for 0 dB kan ændres; brug `774.6m` for dBm i 600 Ω.

### Wattmeter

Forbind **V+** og **V−** over belastningen og **I+** og **I−** i serie med den. Viser effekt og effektfaktor.

### Frekvenstæller

Finder selv triggerniveauet, eller du kan sætte niveau, hysterese og måletid.

### Spektrum- og forvrængningsanalysator

Viser spektret løbende og måler THD i % og dB, THD+N, SINAD og støjgulv.

### Bode-plotter

Forbind **IN** til indgangen og **OUT** til udgangen. Viser forstærkning og fase og regner igen ved hver ændring. Den virker også uden en kørende simulering.

### Logikanalysator, 8 og 16 kanaler

Viser digitale signaler med trigger og cursor. Vælg logikfamilie (*TTL*, *CMOS 5 V*, *3.3 V*, *1.8 V*) eller en egen tærskel. Simulatorens digitale udgange er 3,3 V, så vælg *CMOS 3.3 V* til dem.

### Ordgenerator, 8 og 16 bit

Sender en gentaget række ord og et kloksignal. Skriv ordene hexadecimalt, binært eller som ASCII, eller brug knapperne *Count up*, *Count to FF*, *Walking 1*, *Walking 0* og *Alternate*. Et nyt mønster gælder fra næste start; tryk **Restart simulation**.

### IV-analysator

Tegner karakteristikker for en diode (ben 1 og 2) eller en transistor (alle tre ben), uanset resten af arket. Typen findes automatisk. Er delen en `.subckt`, skal du vælge typen selv.

### Netværksanalysator

Måler S-parametre med valgfri impedans (normalt 50 Ω) og viser dem i dB, i et Smith-kort eller polært.

### Logikkonverter

| Knap | Gør |
|---|---|
| **Circuit → Table** | Finder kredsløbets sandhedstabel |
| **Table → Expression** | Finder det korteste udtryk |
| **Expression → Table** | Regner tabellen ud |
| **Expression → Circuit** | Tegner portene på arket |
| **Expression → NAND** | Tegner det kun med NAND-porte |

Op til otte indgange og én udgang, uden hukommelse. I udtryk er `'` eller `!` NOT, `*` AND, `+` OR og `^` XOR.

### FRA og impedansanalysator

De bruges sammen med `.fra`. Sæt FRA'en i sløjfen med **OUT** ved udgangen af det, der driver, og **IN** dér, hvor signalet går hen. Parametre: `fstart`, `fend`, `dec` (punkter pr. dekade) og `pp` (størrelsen af testsignalet). Impedansanalysatoren måler med en strøm.

## 10. Interaktive og termiske dele

Tryk **F6**, og betjen delene direkte på arket:

| Del | Betjening |
|---|---|
| **Kontakt, trykknap, omskifter** | Klik, eller markér og tryk mellemrum |
| **Potentiometer** | Træk op og ned, eller brug piletasterne; med **Shift** i større skridt |
| **LED** | Lyser efter strømmen. Værdien vælger farven: `LED_RED`, `LED_YELLOW`, `LED_GREEN`, `LED_BLUE`, `LED_WHITE` |
| **7-segment-display** | Fælles katode eller fælles anode |
| **Sikring** | Værdien er mærkestrømmen. Den springer ved overstrøm og er hel igen ved næste start |

### Varme

De termiske dele regner temperatur som en spænding: **1 V er 1 °C**.

- `nmos_heated` og `pmos_heated`: MOSFET'er, der bliver varme. **TJ** er chippens temperatur. **TC** skal forbindes til en køleplade.
- `heat_sink`: værdien er grader pr. watt. Parametrene er varmekapacitet (`cth`) og omgivelsernes temperatur (`ambient`).
- `resistor_heated`: modstand med temperaturkoefficient. **T** er dens temperatur.

## 11. Ark, blokke og låse

### Del kredsløbet op

1. **Sheet → New Sheet…** laver et nyt ark.
2. Tegn en del af kredsløbet, og giv det porte: labels (**N**) af typen input, output eller begge.
3. Gå til et andet ark, og vælg **Place → Sheet Block**.
4. Placér blokken så mange gange, du vil. Dobbeltklik åbner dens ark.

Ændrer du portene bagefter, skal blokken placeres igen. Analyser hører til på det øverste ark.

### Lås en blok

**Sheet → Lock Block…** skjuler blokkens indhold bag en adgangskode. Andre kan forbinde til den, simulere og måle på den, men ikke se tegningen eller de indre signaler. **Unlock Block…** åbner den igen.

> **Glemmer du koden, er tegningen væk.** Gem en kopi først.
> Tegningen er krypteret, men simulatoren skal kunne læse netlisten uden koden, og den kan derfor graves frem af en kyndig person. Brug låse til undervisning og opgaver, ikke til forretningshemmeligheder.

## 12. Kodeblokke

**Place → Code Block…** laver en komponent, som du selv programmerer. Benene og parametrene læses ud af koden. **Start from Example** giver en skabelon, og **Check Code** finder fejl.

Blokkene kører i `.tran` og i realtid. Verilog-A bliver til en rigtig ngspice-model.

<details>
<summary><b>Python: digitalt lavpasfilter</b></summary>

```python
OUTPUTS = ["y"]
PARAMETERS = {"corner": 1000.0}

state = 0.0
last_time = 0.0


def step(time, u):
    global state, last_time
    dt = time - last_time
    last_time = time
    state += (u - state) * (1 - math.exp(-2 * math.pi * corner * dt))
    return state
```

En logisk udgang skrives `"q: bool"`, og en logisk indgang `clk: bool`.
</details>

<details>
<summary><b>C og C++: PI-regulator</b></summary>

```c
PARAM(kp, 2.0)
PARAM(ki, 5000.0)
PARAM(limit, 10.0)

static double total, last_time;

void step(double time, double wanted, double actual, double *drive)
{
    double error = wanted - actual;
    double trial = total + ki * error * (time - last_time);
    double sum = kp * error + trial;
    if (fabs(sum) <= limit)
        total = trial;
    last_time = time;
    *drive = fmax(-limit, fmin(limit, sum));
}
```

Pointere er udgange. `max_step(tid)` begrænser næste tidsskridt, så en flanke rammes præcist.
</details>

<details>
<summary><b>Verilog: tæller</b></summary>

```verilog
`timescale 1ns/1ps
module counter #(parameter LAST = 9) (
    input clk,
    input reset,
    output reg [3:0] q,
    output carry
);
    assign carry = (q == LAST);
    initial q = 0;

    always @(posedge clk or posedge reset)
        if (reset)      q <= 0;
        else if (carry) q <= 0;
        else            q <= q + 1;
endmodule
```
</details>

<details>
<summary><b>Verilog-A: diode med seriemodstand</b></summary>

```verilog
`include "disciplines.vams"
module softdiode(anode, cathode);
    inout anode, cathode;
    electrical anode, cathode, inner;
    parameter real isat = 1e-14 from (0:inf);
    parameter real n = 1.0 from (0:10);
    parameter real rs = 1.0 from (0:inf);

    analog begin
        I(anode, inner) <+ V(anode, inner) / rs;
        I(inner, cathode) <+ isat * (limexp(V(inner, cathode) / (n * $vt)) - 1);
    end
endmodule
```
</details>

Parameteren `sample`, for eksempel `10u`, giver blokken en fast sampletid. Udgangene kommer ét tidsskridt efter indgangene.

## 13. Python-scripts

Panelet **Python** har en editor, en konsol og færdige eksempler under **Script → New from Example**. Scripts gemmes i projektet. **Ctrl+Enter** kører scriptet. Variablen `circuit` er tegningen i vinduet.

```python
circuit["R1"].value = "2.2k"
results = circuit.run(".ac dec 50 10 100k")
print(results.measure("MAX db(V(out))"))
plot(results, "V(out)")
```

| Kald | Gør |
|---|---|
| `circuit["R1"].value` | Læser eller ændrer en værdi |
| `circuit["R1"].number` | Værdien som tal |
| `circuit["R1"].tolerance`, `.params`, `.enabled` | Tolerance, parametre, med eller uden i simuleringen |
| `circuit.run(...)` | Kører analyserne på arket eller dem, du skriver |
| `circuit.parameter("R")`, `.set_parameter("R", 1000)` | Læser og ændrer en `.param` |
| `circuit.add_directive(...)`, `.remove_directive(...)` | Tilføjer og fjerner direktiver |
| `results["V(out)"]` | NumPy-array med kurven |
| `results.x("V(out)")` | Tid, frekvens eller sweep |
| `results.names()` | Alle signaler |
| `results.measure("RMS V(out)")` | Et tal fra en kurve |
| `results.figure("fc")` | Resultatet af en `.meas` |

### Uden for programmet

Samme klasse kan bruges i dine egne scripts, når de køres fra projektmappen:

```python
from core.api import Circuit

circuit = Circuit.open("examples/opensimeda/04_common_emitter.osim")
circuit["R1"].value = "33k"
results = circuit.run()
print(results["V(out)"].max())
Circuit.release()
```

## 14. Find komponentværdier

**Simulate → Find Component Values…** søger efter værdier, der opfylder dine mål.

1. Skriv en `.meas` på arket for det, der skal opfyldes, for eksempel `.meas ac fc WHEN mag(V(out))=0.7071`.
2. Vælg de dele, der må ændres, med grænser og række (E6, E12, E24, E48 eller E96).
3. Tilføj et eller flere mål: *equals*, *at most*, *at least*, *minimize* eller *maximize*.
4. Tryk **Start** og til sidst **Use Values**.

Resultatet er værdier, der kan købes, og de er simuleret.

## 15. Fejlfinding i kredsløbet

### Kontrol af kredsløbet

**F8** leder efter fejl, og kontrollen kører også før hver simulering. Fejl er røde på arket, og advarsler er orange. Højreklik på mærket for en forklaring og, når det er muligt, en rettelse med ét klik.

Den finder blandt andet manglende stel, ben uden forbindelse, net uden vej til stel, spændingskilder i sløjfe, udgange koblet sammen, chips uden forsyning, ugyldige værdier og manglende modeller.

### Når simuleringen ikke konvergerer

**Convergence Doctor** (menuen *Simulate*) prøver selv andre indstillinger: anden integrationsmetode, løsere tolerancer, små parasitter til stel og udjævning af spring. Loggen fortæller, hvad der hjalp. Vælg **Keep these settings** for at skrive det på arket. Bemærk, at ændringerne kan påvirke nøjagtigheden.

### Se, hvad der bliver simuleret

**Simulate → Show Netlist** viser den tekst, som ngspice får.

## 16. Filer, import og eksport

Projekter gemmes som `.osim`. En fil fra et andet program åbnes med **File → Open…** og bliver et nyt projekt; originalen ændres ikke. Eksport ligger under **File → Export**.

| Format | Filer | Åbn | Eksport | Bemærkning |
|---|---|:---:|:---:|---|
| OpenSimEDA | `.osim` | ✔ | ✔ | Eget format |
| SPICE-netliste | `.cir` `.net` `.sp` `.ckt` `.spice` | ✔ | ✔ | Diagrammet tegnes automatisk ud fra netlisten |
| LTspice | `.asc` | ✔ | ✔ | Læser også tilhørende `.asy`-symboler |
| QSPICE | `.qsch` | ✔ | ✔ | Læser også symboler og kildekode til C++- og Verilog-blokke |
| KiCad | `.kicad_sch` | ✔ | ✔ | Symboler, ben og fodaftryk følger med |
| Qucs-S | `.sch` | ✔ | ✔ | Nogle dele skrives i egne filer ved siden af |
| Micro-Cap 12 | `.cir` | ✔ | delvis | Skriver R, C, L, dioder, spændingskilder og stel |
| Multisim, netliste | `.cir` | ✔ | ✔ | Som SPICE-netliste |
| Multisim, design | `.ms14` | bedste forsøg | – | Den elektriske side læses, og diagrammet tegnes automatisk |

Netlister med over 150 dele tegnes som rækker med navngivne net i stedet for et almindeligt diagram.

Låste blokke og kodeblokke kan ikke eksporteres til andre programmer. Kan noget ikke oversættes, står det i loggen.

**Sikkerhedskopi:** ændringer, der ikke er gemt, kopieres hvert minut. Stopper programmet uventet, tilbydes kopien ved næste start.

## 17. Rapport, stykliste og printplade

### Rapport

**File → Report…** laver en PDF eller HTML-side. Vælg mellem diagram for alle ark, graf, målinger, stykliste og netliste. **File → Print…** udskriver arket eller grafen. Billeder tegnes på hvid baggrund for at spare blæk.

### Stykliste

**File → Parts and Board…** viser, hvad der skal købes. Ens dele lægges sammen, og kilder, prober og instrumenter udelades. Udfyld fodaftryk, producent og varenummer, og gem som Excel (`.xlsx`) eller CSV.

### Netliste til printplade

Samme vindue gemmer en netliste til **KiCad**, **Altium (Protel)**, **OrCAD**, **PADS** og **Eagle**.

> **Kontrollér altid benene.** SPICE nummererer en transistors ben kollektor, basis, emitter, men det gør den rigtige komponent ikke. **Suggest Footprints and Legs** udfylder benene for dele, som programmet kender. Se efter i databladet for alle andre. En fejl her giver en printplade, der ikke virker.

## 18. Kommandolinje

Med `-b` simuleres et kredsløb uden vindue. Det kan bruges i scripts og automatiske test.

```powershell
.\.venv\Scripts\python.exe main.py -b examples\opensimeda\04_common_emitter.osim --set R1=33k -m "PP V(out)" -o resultat.csv
```

| Valg | Betydning |
|---|---|
| `-o`, `--output FIL` | Gemmer som `.raw`, `.csv` eller `.json`. Kan bruges flere gange |
| `-s`, `--set NAVN=VÆRDI` | Ændrer en del, for eksempel `R1=4.7k` |
| `-p`, `--param NAVN=VÆRDI` | Ændrer eller tilføjer en `.param` |
| `-a`, `--analysis DIREKTIV` | Bruges i stedet for analyserne i filen |
| `-m`, `--measure TEKST` | Udskriver et tal, for eksempel `"RMS V(out)"` |
| `--signals LISTE` | Hvad der gemmes, for eksempel `"V(out),V(out)*I(R1)"` |
| `--threads N` | Højst så mange kerner |
| `--decimal-comma` | CSV med decimalkomma til dansk Excel |
| `--allow-code` | Tillader programkode i kredsløbet. Kun til filer, du stoler på |
| `-q`, `--quiet` | Ingen beskeder om fremdrift |

| Slutkode | Betydning |
|:---:|---|
| 0 | I orden |
| 1 | Fejl i kredsløb eller simulering |
| 2 | Forkert kommando |
| 3 | Kredsløbet indeholder kode, der ikke er tilladt |

## 19. Styring fra andre programmer

[`core/client.py`](core/client.py) kan kopieres til et andet Python-projekt og kræver kun NumPy. Den kan starte en simulator uden vindue eller forbinde til det åbne program.

```python
from client import Simulator

with Simulator.launch("filter.cir", program="C:/OpenSimEDA/main.py") as simulator:
    simulator["R1"] = 4700
    simulator.run()
    print(simulator.read("V(out)").max(), simulator.measure("RMS V(out)"))
```

`program` er stien til `main.py`. Kør med den Python, der har programmets pakker, eller angiv den med `python=`.

For at styre det åbne vindue: slå **Simulate → Allow Programs to Connect** til, og brug `Simulator.connect()`. Værdier kan ændres og læses, mens kredsløbet kører, så du kan lave regulering udefra med `realtime()`, `latest()` og `stop()`.

## 20. Indstillinger og brugerdata

Dine egne filer ligger i `OpenSimEDA` i din brugermappe og røres ikke af opdateringer:

| Mappe | Indhold |
|---|---|
| `library` | Egne dele, sikkerhedskopier (`backup`) og `crash.log` |
| `code` | Oversatte kodeblokke |
| `online` | Hentede modelsamlinger |
| `tools` | OpenVAF, hvis du bruger Verilog-A |

Miljøvariabler:

| Variabel | Betydning |
|---|---|
| `OPENSIMEDA_LIBRARY` | Anden mappe til eget bibliotek |
| `OPENSIMEDA_HOME` | Anden mappe til resten |
| `OPENSIMEDA_TEMP` | Mappe til midlertidige resultater, for eksempel på en hurtig disk |
| `OPENSIMEDA_THREADS` | Højeste antal kerner |
| `OPENSIMEDA_OPENGL` | `0` slår grafikkortet fra |
| `OPENSIMEDA_CC`, `OPENSIMEDA_CXX`, `OPENSIMEDA_OPENVAF` | Andre compilere |
| `NGSPICE_LIBRARY` | Sti til en anden ngspice |

Alle genvejstaster kan ændres i **Edit → Keyboard Shortcuts…**.

## 21. Sikkerhed

- **Kode i andres filer** kører først, når du har sagt ja. Det gælder kodeblokke, scripts og kommandoer til ngspice. Sig kun ja til kilder, du stoler på: koden kan alt det, du selv kan på maskinen.
- **Forbindelser** fra andre programmer er slået fra fra start, virker kun på samme maskine og kræver en ny nøgle hver gang.
- **Netværk:** programmet går kun på nettet, når du bruger Online Library. Den henter kun fra GitHub.
- **Help → Pack Error Report…** samler oplysninger til fejlsøgning i en ZIP-fil, som du selv gemmer. Du vælger, om kredsløbet skal med.

---

# Opslag

## Alle genvejstaster

<details open>
<summary><b>Tegning</b></summary>

| Tast | Funktion | | Tast | Funktion |
|---|---|---|---|---|
| **W** | Ledning | | **R** | Modstand |
| **B** | Bus | | **C** | Kondensator |
| **N** | Navn på net eller port | | **L** | Spole |
| **T** | Tekst eller direktiv | | **D** | Diode |
| **G** | Stel | | **Q** | NPN-transistor |
| **V** | Spændingskilde | | **I** | Strømkilde |
| **Ctrl+R** | Drej | | **E** | Spejl |
| **M** | Flyt uden ledninger | | **F2** | Ret værdi |
| **H** | Fremhæv net | | **Mellemrum** | Drej under placering, eller betjen kontakt |
| **Esc** | Afbryd | | **Enter** | Afslut ledning |
</details>

<details open>
<summary><b>Simulering og visning</b></summary>

| Tast | Funktion | | Tast | Funktion |
|---|---|---|---|---|
| **F1** | Hjælp til det under musen | | **F4** | Vælg analyse |
| **F5** | Kør | | **Shift+F5** | Stop |
| **F6** | Realtid | | **F7** | Pause |
| **F8** | Kontrollér kredsløbet | | **P** | Probe |
| **O** | Arbejdspunkt på arket | | **C** | Cursorer (i grafen) |
| **F** | Vis alt | | **Z** | Zoom til område |
| **Ctrl +** | Zoom ind | | **Ctrl −** | Zoom ud |
</details>

<details open>
<summary><b>Filer og redigering</b></summary>

| Tast | Funktion | | Tast | Funktion |
|---|---|---|---|---|
| **Ctrl+N** | Ny | | **Ctrl+O** | Åbn |
| **Ctrl+S** | Gem | | **Ctrl+Shift+S** | Gem som |
| **Ctrl+P** | Udskriv | | **Ctrl+A** | Markér alt |
| **Ctrl+Z** | Fortryd | | **Ctrl+Y** | Gentag |
| **Ctrl+C** | Kopiér | | **Ctrl+X** | Klip |
| **Ctrl+V** | Sæt ind | | **Ctrl+D** | Duplikér |
| **Del** | Slet | | **Ctrl+Enter** | Kør script (i Python-panelet) |
</details>

## Problemer og løsninger

| Problem | Prøv dette |
|---|---|
| Programmet starter ikke | Start det fra PowerShell, og læs beskeden. Mangler et modul, så kør `pip install -r requirements.txt` igen |
| ngspice findes ikke | Kontrollér, at mapperne `Spice64_dll` og `Spice64` er med. Alternativt: angiv `NGSPICE_LIBRARY` |
| Tegningen ser forkert ud eller blinker | Slå **View → Use Graphics Card** fra, eller sæt `OPENSIMEDA_OPENGL=0` før start |
| `.ac` giver en flad nullinje | Giv en kilde værdien `AC 1` |
| "The circuit has no ground" | Tryk **G**, og forbind stel |
| "Singular matrix" | Led efter net uden vej til stel og spændingskilder i sløjfe. Tryk **F8** |
| "Timestep too small" | Lad Convergence Doctor være slået til, eller prøv `.options method=gear` |
| Oscillatoren starter ikke | Giv den et skub med `.ic` |
| Kurven er kantet | Angiv et største tidsskridt i `.tran` |
| Modstanden virker som en kortslutning | Står der `1M` i stedet for `1Meg`? |
| C-blokken står stille første gang | Zigs første oversættelse kan tage flere minutter |
| Programmet er brudt ned | Åbn det igen, tag imod sikkerhedskopien, og brug **Help → Pack Error Report…** |

## Kendte begrænsninger

- **Platform:** kun testet på Windows. Den bærbare udgave er kun prøvet på udviklingsmaskinen, og der er intet installationsprogram.
- **Multisim `.ms14`** kan kun læses, og læsningen er ikke bekræftet på et bredt udvalg af rigtige filer.
- **Eksporterede eksempler** er kun åbnet i OpenSimEDA og ikke systematisk prøvet i de andre programmer.
- **Netlister til printplader:** kun KiCad-formatet er kontrolleret mod et andet program. Altium, OrCAD, PADS og Eagle er skrevet efter formatbeskrivelserne.
- **Udskrift** er prøvet til PDF, ikke på en fysisk printer.
- **Instrumenter, tolerancer og `.step` på en komponent** virker kun på det øverste ark. Brug parametre til underark.
- **Verilog** oversættes til Python-funktioner. Det dækker det almindelige sprog, men ikke for eksempel `fork`, `specify` og `` `include ``.
- **Logikkredsene i biblioteket** er adfærdsmodeller og ikke modeller på transistorniveau.
- **Switchende kredsløb med `.fra`:** forstærkningen er usikker langt under krydsfrekvensen. Sæt `pp` op.
- **Digitale signaler** gemmes ikke i `.raw`-filer og vises i grafen, når kørslen er slut eller stoppet.
- **F1** virker ikke inde i dialoger, der spærrer for hovedvinduet.

Simulering er et værktøj og ikke et bevis. Kontrollér altid et kredsløb på et rigtigt print, især når netspænding, store strømme eller sikkerhed er involveret.

## For udviklere

### Mapper

| Mappe | Indhold |
|---|---|
| `core/` | Datamodel, netliste, analyser, simulatormotor og bibliotek. Uden brugerflade |
| `core/engine/` | Forbindelsen til ngspice med `ctypes` |
| `core/analysis/` | Analyser, udtryk, målinger og resultatfiler |
| `core/code/` | Kodeblokke og compilere |
| `io_parsers/` | Læser og skriver de andre programmers filer |
| `ui/` | Vinduet, arket, grafen og dialogerne |
| `ui/instruments/` | De virtuelle instrumenter |
| `examples/` | Eksempler i alle formater; se [examples/README.md](examples/README.md) |
| `tests/` | Automatiske test |
| `tools/` | Bygger bibliotek, bærbar udgave og filliste |

[FILLISTE.md](FILLISTE.md) viser, hvor hver fil hører til.

### Test

```powershell
.\.venv\Scripts\python.exe -m pytest
```

```powershell
.\.venv\Scripts\python.exe -m mypy
```

```powershell
.\.venv\Scripts\python.exe -m tools.benchmark
```

Den sidste måler hastigheden og advarer, hvis noget er blevet 20 % langsommere end sidst.

Test, der kræver ngspice, springes over, hvis den ikke findes. Typekontrollen er streng (`mypy --strict`).

Test, der kræver mappen `library/`, springes også over, da den ikke ligger på GitHub.

## Licens

OpenSimEDA er udgivet under **GNU Affero General Public License v3**. Se [LICENSE](LICENSE).

**Licensen dækker ikke andres modeller.** Modeller, du selv henter eller importerer, har deres egne vilkår. Læs dem, før du deler modellerne eller projekter, der indeholder dem.

ngspice og de øvrige biblioteker har deres egne licenser. OpenSimEDA er et selvstændigt projekt uden tilknytning til producenterne af LTspice, QSPICE, Multisim, KiCad, Qucs-S eller Micro-Cap. Navnene tilhører deres ejere.

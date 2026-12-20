# The Proflame 2 radio protocol

There is no public specification for SIT's Proflame 2 protocol. This description comes from the original
[SmartFire](https://github.com/johnellinwood/smartfire) README by its author, who reverse engineered it, with
corrections from testing on a real remote and from [HACS-Proflame2](https://github.com/jeffgregx2/HACS-Proflame2).
The transmitter's filing is [FCC ID T99058402300](https://fcc.report/FCC-ID/T99058402300).

| Contents | |
|---|---|
| [At a glance](#at-a-glance) | The numbers |
| [Bursts](#bursts) | How a command goes on the air |
| [Encoding](#encoding) | Chips, symbols and words |
| [Packet structure](#packet-structure) | The seven words |
| [Command words](#command-words) | Where each fireplace setting lives |
| [Error-detection words](#error-detection-words) | How the check words are computed |
| [Worked example](#worked-example) | One packet, decoded |
| [Behavior worth knowing](#behavior-worth-knowing) | What the receiver and remote do |
| [Corrections to the original description](#corrections-to-the-original-description) | What testing changed |
| [Credits](#credits) | Where this description comes from |

## At a glance

| Property | Value |
|---|---|
| Carrier | About 315 MHz. The FCC filing says 314.973 MHz; one tested remote measured 314.925 MHz, others about 315.06 MHz. The listen stage's sweep finds yours, and the learn stage saves it. |
| Modulation | On-off keying (OOK) |
| Chip rate | 2400 chips per second |
| Packet | 7 words of 13 bits: 91 bits, 182 chips |
| Burst | The same packet 5 times, separated by gaps of low chips |
| Burst length | About 0.43 s with 22-chip gaps |
| State | Every packet carries the complete fireplace state |

## Bursts

Each button press sends one burst: five copies of the same packet, separated by a gap of low chips.

```
 |<--------- 182 chips --------->|<- gap ->|<--------- 182 chips --------->|<- gap ->| ... 5 copies
 [            packet             ]  000000  [            packet             ]  000000
```

The gap length varies by remote. HACS-Proflame2 measured 11 to 12 chips on its remote; the original SmartFire
transmitter used 18; the remote tested with this project measured about 22 (85.2 ms from one copy's start to the
next). This project transmits five copies with a 12-chip gap by default, and uses the timing measured by the learn
stage, within its transmit limits, when there is one.

## Encoding

Each bit becomes two chips, a variant of Manchester encoding:

| Symbol | Chips | Used for |
|---|---|---|
| `0` | `01` | Data |
| `1` | `10` | Data |
| `S` | `11` | Synchronization, at the start of each word |
| `Z` | `00` | Padding |

## Packet structure

A packet is seven 13-bit words:

| Word | Content |
|---|---|
| 1, 2, 3 | The remote's identity (its serial number) |
| 4 | Command word 1 |
| 5 | Command word 2 |
| 6 | Error-detection word 1, computed from command word 1 |
| 7 | Error-detection word 2, computed from command word 2 |

Every word has the same frame:

| Bit | 1 | 2 | 3–10 | 11 | 12 | 13 |
|---|---|---|---|---|---|---|
| Content | `S` sync | `1` guard | 8 data bits | padding | parity | `1` guard |

- **Padding** is `1` in the first word and `0` in all the others.
- **Parity** covers the data and padding bits: `0` for an even number of ones, `1` for odd.

```
        Bit
        1   2   3   4   5   6   7   8   9  10  11  12  13
Word |----------------------------------------------------|
   1 | S | 1 |      Serial Number             | 1 |Par| 1 | Serial Word 1
     |----------------------------------------------------|
   2 | S | 1 |      Serial Number             | 0 |Par| 1 | Serial Word 2
     |----------------------------------------------------|
   3 | S | 1 |      Serial Number             | 0 |Par| 1 | Serial Word 3
     |----------------------------------------------------|
   4 | S | 1 |CPI|    Light   | 0 | 0 |Th.|Pwr| 0 |Par| 1 | Command Word 1
     |----------------------------------------------------|
   5 | S | 1 |Fnt|     Fan    |Aux|   Flame   | 0 |Par| 1 | Command Word 2
     |----------------------------------------------------|
   6 | S | 1 |      ECC       |      ECC      | 0 |Par| 1 | Error Detection Word 1
     |----------------------------------------------------|
   7 | S | 1 |      ECC       |      ECC      | 0 |Par| 1 | Error Detection Word 2
     |----------------------------------------------------|
```

**Serial number.** To control a fireplace, either copy an existing remote's serial (what this project's learn stage
does) or pair a new one with the receiver. Some remotes use a longer, 10-word format, documented by
HACS-Proflame2; this project implements the 7-word format.

## Command words

Data bits, most significant first:

**Command word 1**

| Bits | 7 | 6–4 | 3–2 | 1 | 0 |
|---|---|---|---|---|---|
| Field | Pilot (1 = continuous, CPI; 0 = intermittent, IPI) | Light level | Always `00` | Thermostat | Power |

**Command word 2**

| Bits | 7 | 6–4 | 3 | 2–0 |
|---|---|---|---|---|
| Field | Front flame (split burner) | Fan level | Auxiliary outlet | Flame level |

- One-bit fields: `1` is on.
- Levels are 0 to 6 (0 is off, 6 is high). 7 isn't allowed.
- Every packet carries all the fields, so the receiver always gets the full state.

## Error-detection words

Each error-detection word is computed from its command word, one 4-bit nibble at a time, with two constants per
word that differ between remotes:

```
A = high nibble of the command word        X = high nibble of the error-detection word
B = low nibble of the command word         Z = low nibble of the error-detection word
C, D = the remote's constants for this word

X = (C ^ (A << 1) ^ A ^ (B << 1)) & 0xF
Z = (D ^ A ^ B) & 0xF
```

For the original author's remote: word 6 uses C = `0b1101`, D = `0`; word 7 uses C = `0`, D = `0b0111`. The
learn stage derives your remote's four constants from its transmissions.

## Worked example

From the original README, decoded:

| Word | Bits (S, guard, data, padding, parity, guard) | Meaning |
|---|---|---|
| Serial 1 | `S1 0010 0101 1 0 1` | |
| Serial 2 | `S1 0111 1010 0 1 1` | |
| Serial 3 | `S1 0000 0010 0 1 1` | |
| Command 1 | `S1 0101 0001 0 1 1` | Pilot IPI, light 5, thermostat off, power **on** |
| Command 2 | `S1 1110 0010 0 0 1` | Front on, fan 6, aux off, flame 2 |
| Error 1 | `S1 0000 0100 0 1 1` | |
| Error 2 | `S1 0110 1011 0 1 1` | |

The chip string, as received (181 chips; the final low chip of the last guard isn't shown):

```
1110010110010110011010011011100110101010011001011010111001010101010110010110101110011001100101011001101011101010100101011001010110111001010101011001010110101110011010011001101001101
```

## Behavior worth knowing

| Behavior | Detail |
|---|---|
| **No acknowledgement** | In testing, the receiver beeped when its state changed, and no radio reply was observed. A command that doesn't change anything is silent. The original README said the receiver echoes commands; later projects saw no reply either. |
| **Last command wins** | The receiver adopts the state in the last packet it hears. |
| **The remote re-sends** | The handheld remote re-sends its last state once, 5 to 14 minutes after its last button press in testing, even after OFF. Take its batteries out while another transmitter is in control. |
| **The remote is modal** | Its mode button cycles flame, fan and light; the arrows change the selected item; each change sends one burst. |
| **ON sets flame 6** | The remote's ON button turns the fire on at the highest flame. |

## Corrections to the original description

| Original | Correction | Evidence |
|---|---|---|
| Transmitted at 314,973 kHz | About 315 MHz; individual remotes vary (314.925 and about 315.06 MHz measured) | Measured with the listen stage; other projects |
| Gap of 12 low chips (the original code used 18) | Varies by remote: 11–12, 18 and about 22 observed | Measured with the learn stage; HACS-Proflame2 |
| The receiver echoes each command | No echo observed; the receiver only beeps on a state change | HACS-Proflame2 and other projects |
| Example: thermostat on, power off | Thermostat off, power **on** (command word 1 is `0x51`; bit 0 is power) | This project's protocol tests; HACS-Proflame2 |
| Example bit string | 181 chips; the final low chip of the last guard is missing | This project's protocol tests |
| Error-detection formula written with `x` and `y` | The same formula, written with the defined names A and B | |

## Credits

| Credit | For |
|---|---|
| [johnellinwood/smartfire](https://github.com/johnellinwood/smartfire) | The original reverse engineering and protocol description that this document is based on |
| [jeffgregx2/HACS-Proflame2](https://github.com/jeffgregx2/HACS-Proflame2) | Gap timing, the power bit, and the receiver's lack of acknowledgement |
| [dangerouslaser/proflame2-esp](https://github.com/dangerouslaser/proflame2-esp) | Testing that the receiver sends no reply |
| [j2deen/proflame2-esp](https://github.com/j2deen/proflame2-esp) | Carrier frequency measurements |

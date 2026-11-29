# Domain research: how cold-chain excursions are handled in practice

Before the event, we sent general information requests to public-health bodies in several countries, asking
how temperature excursions in vaccine storage are usually documented and escalated, and who decides what
happens to the affected stock. We also read the public guidance they pointed to. This page summarises what
came back and which parts of Frigil's design each answer supports.

> **What this is, and what it is not.** These were general information requests. In most cases no details of
> Frigil were shared. No institution reviewed, validated, endorsed or collaborated on Frigil, and none should
> be read as doing so. One authority stated explicitly that it cannot endorse an individual organisation's
> protocol. Frigil runs on synthetic data and fictional policy profiles only; nothing below is imported into
> its thresholds. Only institution names are given here; the original replies are kept privately.

## Who answered and what they said (summarised)

| Institution | What the reply said, in short |
| --- | --- |
| **US CDC**, cold-chain team | Assessing an excursion is for the manufacturer of the affected vaccine; pointed to the *Vaccine Storage and Handling Toolkit* (July 2026) for what to document. |
| **UK Health Security Agency** | Gives expert advice to the NHS for national programmes, but does not set up local delivery; routing and organisation questions go to NHS England and the local Integrated Care Board. |
| **Ontario Ministry of Health**, Canada | Storage, handling and excursion reporting are handled with the local public-health unit. |
| **Toronto Public Health**, Canada | Pointed to its public procedure for publicly funded vaccine: keep affected vaccine apart, report through the local form, and neither use nor discard it until assessed. For privately bought vaccine, contact the manufacturer. |
| **Comunidad de Madrid**, Spain | Pointed to its official guidance for vaccination centres: affected vaccine is held at +2 to +8 °C, marked "do not use" and reported to the regional prevention area with the data-logger record; the region's report decides how it is managed, and incidents are cumulative. |
| **Centre for Health Protection**, Hong Kong | Doctors in subsidised programmes follow each programme's own guidelines; the authority cannot endorse an individual doctor's or institution's protocol. |
| **Robert Koch Institute**, Germany | General referral to the Paul-Ehrlich-Institut or the manufacturers. |
| **RIVM**, Netherlands | Documentation and escalation depend on whether stock comes from the national programme (programme guidance, internal coordinator, RIVM) or was bought privately (internal quality, the marketing-authorisation holder and/or the national regulator, per local protocol). |
| **Queensland Health**, Australia | For state-funded stock: quarantine immediately, label "do not use", keep at +2 to +8 °C, report to the state programme, which involves the local public-health unit; do not discard until advised. Light exposure can also be reportable. Privately bought stock goes to the manufacturer. |
| **Ministry of Health**, Brazil | Excursions of stock bought and distributed by the national programme follow an official notification flow and a technical note; exposures are cumulative; private-sector stock is excluded and goes to the manufacturer. |

## What the answers have in common, and where it shows in Frigil

| Finding | Frigil design decision |
| --- | --- |
| The decision on whether stock is still usable belongs to the manufacturer or the competent authority, never to the site's night shift. | Frigil has **no tool** that can release, use, discard or dispense stock. Every run ends with a report for a person, and the incident notice says not to use or discard stock until the responsible person decides ([SAFETY.md](../SAFETY.md)). |
| Affected stock is set apart, labelled "do not use" and kept cold until assessed. | Lots can be put on **quarantine or administrative hold in the sandbox**, a reversible state only a person can lift; a transfer to the backup fridge is a *request* for a person to carry out. |
| The route depends on the region, the programme and whether stock is public or private. There is no single worldwide rule. | Behaviour comes from **versioned policy profiles** that declare their jurisdiction, facility type, supply type and products, are approved by a named role with a review date, and are pinned by hash in every run ([policies/](../policies/)). Both shipped profiles are fictional. |
| Without the local procedure, nobody should invent one. | Without an approved profile Frigil still documents, holds and escalates internally, but ends in **`pending_local_policy`** instead of guessing limits (scenario S13). |
| Exposures add up, and the data-logger record is part of the report. | Profiles carry a **cumulative exposure budget**; the report keeps every raw reading, how it was validated and the evidence used. |

Collected in October and November 2026, before the hackathon. Public pages change; for any real decision,
the current product information, the manufacturer, the competent authority and the local procedure prevail.

"""Convert Colorado's certified 2026 general election workbook to an
OpenElections county-level CSV.

Reads "2026 Colorado General candidate results by county (official SOS
certified).xlsx", which is in 2026/general/ of openelections-sources-co, and
writes 2026/20261103__co__general__county.csv.

The workbook has one row for each candidate and county, a total after each
candidate and a "Total Votes" row after each contest. Each of those totals is
checked against the rows above it. Anything unexpected (an office, a party, a
county, a count that is not a whole number) stops the run with the sheet and
row, and no file is written.

Column conventions match 2026/20260630__co__primary__county.csv. The workbook
does not mark write-in candidates: WRITE_INS lists the ten that the certified
statewide abstract of votes cast marks. CORRECTIONS lists the one value that
is written differently from the workbook, and why.

Requires openpyxl.

Usage:
    python3 parser_2026_general_county.py <workbook.xlsx> 2026/20261103__co__general__county.csv
"""
from __future__ import annotations

import csv
import dataclasses
import io
import re
import sys
from pathlib import Path

import openpyxl

SHEET = '2026GeneralCandidateResults'
COLUMNS = ('Office', 'Candidate', 'Party', 'County', 'Votes Received', 'Percent of Total Vote')
HEADER = ('county', 'office', 'district', 'party', 'candidate', 'votes')
STATEWIDE, NUMBER, LETTER = '', r'[1-9]\d?', r'[A-Z]'
RTD = 'Regional Transportation District'
# The workbook's office -> the project's office, and what its district looks like
OFFICES = {
    'United States Senator': ('U.S. Senate', STATEWIDE),
    'United States Representative': ('U.S. House', NUMBER),
    'Governor/Lieutenant Governor': ('Governor', STATEWIDE),
    'Secretary of State': ('Secretary of State', STATEWIDE),
    'State Treasurer': ('State Treasurer', STATEWIDE),
    'Attorney General': ('Attorney General', STATEWIDE),
    'State Board of Education Member': ('Director of State Board of Education', NUMBER),
    'Regent of the University of Colorado': ('Regent of the University of Colorado', NUMBER),
    'State Senate': ('State Senator', NUMBER),
    'State Representative': ('State Representative', NUMBER),
    RTD: ('Regional Transportation District Director', LETTER),
}
PARTIES = {
    'Democratic Party': 'DEM', 'Republican Party': 'REP', 'Libertarian Party': 'LIB', 'Unity Party': 'UNI',
    'American Constitution Party': 'ACN', 'Approval Voting Party': 'AVP', 'Forward Party': 'FWD', 'Center Party': 'CEN',
    'Unaffiliated': 'UAF',
}
# The workbook does not say who was a write-in. The certified statewide abstract of the same election marks these.
WRITE_INS = {
    ('United States Senator', 'Donald Willoughby'), ('United States Senator', 'Will Powers'),
    ('United States Senator', 'Ryan Apelbaum'),
    ('United States Representative - District 1', 'Kevin StClair'),
    ('United States Representative - District 1', 'John Wren'),
    ('United States Representative - District 1', 'Stephen Replin'),
    ('United States Representative - District 4', 'Luis Galvan'),
    ('United States Representative - District 5', 'Steven Fuller'),
    ('State Representative - District 16', 'Isaac Contreras'),
    ('State Representative - District 17', 'Sherrea Sterling'),
}
# Where other official forms of the same results show the workbook's party to be wrong:
# (office, candidate) -> (the party the workbook prints, the party written). An entry the workbook no longer needs stops the run.
CORRECTIONS = {
    # LBR on page 28 of the certified statewide abstract (page 29 of the PDF), and in the summary results of Elbert,
    # Lincoln and Kit Carson counties
    ('State Representative - District 56', 'Amy L. Lunde'): ('Democratic Party', 'Libertarian Party'),
}
COUNTIES = tuple(c.strip() for c in '''Adams, Alamosa, Arapahoe, Archuleta, Baca, Bent, Boulder, Broomfield, Chaffee, Cheyenne, Clear Creek,
    Conejos, Costilla, Crowley, Custer, Delta, Denver, Dolores, Douglas, Eagle, El Paso, Elbert, Fremont, Garfield, Gilpin,
    Grand, Gunnison, Hinsdale, Huerfano, Jackson, Jefferson, Kiowa, Kit Carson, La Plata, Lake, Larimer, Las Animas,
    Lincoln, Logan, Mesa, Mineral, Moffat, Montezuma, Montrose, Morgan, Otero, Ouray, Park, Phillips, Pitkin, Prowers,
    Pueblo, Rio Blanco, Rio Grande, Routt, Saguache, San Juan, San Miguel, Sedgwick, Summit, Teller, Washington, Weld,
    Yuma'''.split(','))


class WorkbookError(Exception):
    """The workbook holds something this converter does not understand."""


@dataclasses.dataclass
class Candidate:
    name: str
    party: str
    votes: dict[str, int] = dataclasses.field(default_factory=dict)
    total: int | None = None


@dataclasses.dataclass
class Contest:
    title: str
    office: str
    district: str
    candidates: list[Candidate] = dataclasses.field(default_factory=list)
    closed: bool = False


def office(title: str) -> tuple[str, str]:
    """(office, district) as the project writes them."""
    name, dash, district = title.partition(' - District ')
    if name not in OFFICES:
        raise WorkbookError(f'unknown office {title!r}')
    known, pattern = OFFICES[name]
    if bool(dash) != bool(pattern) or not re.fullmatch(pattern, district):
        raise WorkbookError(f'unexpected district in {title!r}')
    return known, district


def party(value: str | None, title: str, name: str) -> str:
    if (title, name) in CORRECTIONS:
        printed, written = CORRECTIONS[title, name]
        if value != printed:
            raise WorkbookError(f'{name} is corrected from {printed!r}, but the workbook now prints {value!r}: '
                                'check the entry in CORRECTIONS')
        value = written
    if value is None and title.startswith(RTD):
        return ''  # a nonpartisan office
    if value not in PARTIES:
        raise WorkbookError(f'unknown party {value!r}')
    return PARTIES[value]


def person(name, title: str) -> str:
    """The name as the project writes it: nicknames in double quotes, write-ins marked."""
    if not isinstance(name, str) or not name or name != ' '.join(name.split()):
        raise WorkbookError(f'unexpected candidate name {name!r}')
    quoted = name.replace("''", '"')
    if quoted.count('"') % 2:
        raise WorkbookError(f'unpaired quotes in candidate name {name!r}')
    return quoted + (' (Write-In)' if (title, name) in WRITE_INS else '')


def count(value) -> int:
    if type(value) is not int or value < 0:
        raise WorkbookError(f'{value!r} is not a count of votes')
    return value


def close(contest: Contest, total: int) -> None:
    """Check a contest once its last row, the total of all its candidates, is read."""
    if any(c.total is None for c in contest.candidates):
        raise WorkbookError(f'{contest.title}: no total for {contest.candidates[-1].name}')
    counties = list(contest.candidates[0].votes)
    for c in contest.candidates:
        if list(c.votes) != counties:
            raise WorkbookError(f'{contest.title}: {c.name} does not have the same counties as {contest.candidates[0].name}')
    if not contest.district and len(counties) != len(COUNTIES):
        raise WorkbookError(f'{contest.title}: {len(counties)} counties for a statewide office')
    if sum(c.total for c in contest.candidates) != total:
        raise WorkbookError(f'{contest.title}: the candidates add up to {sum(c.total for c in contest.candidates)}, '
                            f'the workbook prints {total}')
    contest.closed = True


def add(contests: dict[str, Contest], row: tuple) -> None:
    title, name, affiliation, county, votes, _ = row
    last = next(reversed(contests.values()), None)
    if last is None or title != last.title:
        if last and not last.closed:
            raise WorkbookError(f'{last.title} has no "Total Votes" row before this one')
        if title in contests:
            raise WorkbookError(f'a second block of rows for {title}')
        last = Contest(title, *office(title if isinstance(title, str) else repr(title)))
    if last.closed:
        raise WorkbookError(f'{title}: a row after its "Total Votes"')
    if name == 'Total Votes':
        if affiliation is not None or county is not None or not last.candidates:
            raise WorkbookError(f'unexpected "Total Votes" row {row}')
        close(last, count(votes))
        return
    shown, code = person(name, title), party(affiliation, title, name)
    current = last.candidates[-1] if last.candidates else None
    if current is None or (current.name, current.party) != (shown, code):
        if current and current.total is None:
            raise WorkbookError(f'{current.name} has no total before this row')
        if any(c.name == shown for c in last.candidates):
            raise WorkbookError(f'{shown} is listed twice')
        current = Candidate(shown, code)
        last.candidates.append(current)
    if current.total is not None:
        raise WorkbookError(f'a row for {shown} after the total')
    if county == 'Total':
        if sum(current.votes.values()) != count(votes):
            raise WorkbookError(f'{shown}: the counties add up to {sum(current.votes.values())}, the workbook prints {votes}')
        current.total = votes
    elif county not in COUNTIES:
        raise WorkbookError(f'unknown county {county!r}')
    elif county in current.votes:
        raise WorkbookError(f'a second row for {shown} in {county}')
    else:
        current.votes[county] = count(votes)
    contests[title] = last


def read(path: str | Path) -> list[Contest]:
    book = openpyxl.load_workbook(path, data_only=True)
    if book.sheetnames != [SHEET]:
        raise WorkbookError(f'expected the one sheet {SHEET!r}, found {book.sheetnames}')
    contests: dict[str, Contest] = {}
    ended = False
    for number, row in enumerate(book[SHEET].iter_rows(values_only=True), 1):
        try:
            if number == 1:
                if row != COLUMNS:
                    raise WorkbookError(f'unexpected columns {row}')
            elif ended:
                raise WorkbookError('a row after "End of data"')
            elif row == (None, 'End of data', None, None, None, None):
                ended = True
            else:
                add(contests, row)
        except WorkbookError as e:
            raise WorkbookError(f'sheet {SHEET}, row {number}: {e}') from None
    if not ended or not contests or not list(contests.values())[-1].closed:
        raise WorkbookError(f'sheet {SHEET}, row {number}: the sheet stops before its last total and "End of data"')
    people = {(c.title, p.name.removesuffix(' (Write-In)')) for c in contests.values() for p in c.candidates}
    absent = WRITE_INS - people
    if absent:
        raise WorkbookError(f'sheet {SHEET}: write-in candidates of the abstract without rows: {sorted(absent)}')
    absent = CORRECTIONS.keys() - people
    if absent:
        raise WorkbookError(f'sheet {SHEET}: corrected candidates without rows: {sorted(absent)}')
    return list(contests.values())


def rows(contests: list[Contest]) -> list[tuple]:
    """Contest by contest, county by county, every candidate of the contest together."""
    return [(county.upper(), c.office, c.district, p.party, p.name, p.votes[county])
            for c in contests for county in c.candidates[0].votes for p in c.candidates]


def text(contests: list[Contest]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator='\n')
    writer.writerow(HEADER)
    writer.writerows(rows(contests))
    return out.getvalue()


def main(argv: list[str]) -> None:
    if len(argv) != 2:
        sys.exit('usage: parser_2026_general_county.py <workbook.xlsx> <out.csv>')
    try:
        contests = read(argv[0])
    except WorkbookError as e:
        sys.exit(f'{argv[0]}: {e}. Nothing was written.')
    for (title, name), (printed, written) in CORRECTIONS.items():
        print(f'corrected: {title}, {name}: the workbook prints {printed!r}, written as {PARTIES[written]}', file=sys.stderr)
    target = Path(argv[1])
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text(contests).encode('utf-8'))
    print(f'{target}: {len(rows(contests))} rows, {len(contests)} contests')


if __name__ == '__main__':
    main(sys.argv[1:])

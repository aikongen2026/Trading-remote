"""Official schedule parsers. No guessed releases or actual/consensus figures."""
import calendar
import html
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

FED_CALENDAR = 'https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm'
EIA_CALENDAR = 'https://www.eia.gov/petroleum/supply/weekly/schedule.php'


def text(value):
    return re.sub(r'\s+', ' ', html.unescape(re.sub('<[^>]+>', ' ', value))).strip()


def fomc_events(body, now):
    out=[]
    # Each official year has a separate heading; cross-year month labels use
    # their final month (e.g. Apr/May 30-1). Dates have no invented release time.
    for section in re.split(r'(?=<h[234][^>]*>\s*(?:<a[^>]*>)?\d{4} FOMC Meetings)',body):
        year=re.search(r'(\d{4}) FOMC Meetings',section)
        if not year:
            continue
        for month, days in re.findall(r'fomc-meeting__month[^>]*>(.*?)</div>.*?fomc-meeting__date[^>]*>(.*?)</div>',section,re.S):
            month=text(month).split('/')[-1]
            month_n=next((i for i in range(1,13) if calendar.month_name[i].lower().startswith(month.lower())),None)
            numbers=re.findall(r'\d+',text(days))
            if not month_n or not numbers:
                continue
            try:
                day=datetime(int(year[1]),month_n,int(numbers[-1]),tzinfo=ZoneInfo('America/New_York'))
            except ValueError:
                continue
            if now.date() <= day.date() <= (now+timedelta(days=90)).date():
                out.append({'at':day.date().isoformat(),'name':'FOMC rate decision date',
                            'source':'Federal Reserve','url':FED_CALENDAR,'precision':'DATE_ONLY'})
    return out


def eia_events(body, now):
    plain=text(body).lower()
    if not ('10:30' in plain and 'wednesday' in plain and 'eastern' in plain):
        raise ValueError('EIA_SCHEDULE_FORMAT_CHANGED')
    exceptions={}
    years=set()
    for tr in re.findall(r'<tr[^>]*>(.*?)</tr>',body,re.S|re.I):
        cells=[text(c) for c in re.findall(r'<t[dh][^>]*>(.*?)</t[dh]>',tr,re.S|re.I)]
        if len(cells)<4:
            continue
        try:
            at=datetime.strptime(cells[1],'%B %d, %Y')
            clock=datetime.strptime(cells[3].lower().replace('.','').upper(),'%I:%M %p')
        except ValueError:
            continue
        years.add(at.year)
        wednesday=(at-timedelta(days=(at.weekday()-2)%7)).date()
        exceptions[wednesday]=at.replace(hour=clock.hour,minute=clock.minute,tzinfo=ZoneInfo('America/New_York'))
    if now.year not in years:
        raise ValueError('EIA_SCHEDULE_YEAR_UNVERIFIED')
    out=[]
    local=now.astimezone(ZoneInfo('America/New_York'))
    for n in range(35):
        day=local+timedelta(days=n)
        if day.weekday()!=2 or day.year not in years:
            continue
        at=exceptions.get(day.date(),day.replace(hour=10,minute=30,second=0,microsecond=0))
        if at>=now:
            out.append({'at':at.astimezone(timezone.utc).isoformat(),'name':'EIA petroleum inventories',
                        'source':'EIA','url':EIA_CALENDAR,'precision':'TIME'})
    return out

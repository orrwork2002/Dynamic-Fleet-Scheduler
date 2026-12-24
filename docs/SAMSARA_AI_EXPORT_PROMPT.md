# Reusable Samsara export prompt

Copy the block below. Replace the tag and dates. Use only in the authorized source reporting environment. Development and acceptance use synthetic CSVs.

```text
For hub tag [TAG] and inclusive Pacific start dates [YYYY-MM-DD] through [YYYY-MM-DD], return three UTF-8 CSV files. The date is the local day the shift began in America/Los_Angeles. Include overnight shifts once. Do not invent records, arrival times, classifications, IDs, coverage or denominators. If you cannot supply an export, identify the gap outside the CSV. Do not include addresses, route locations, employee emails, medical details or manager notes. Keep the two legacy address columns empty for compatibility.

Use the three exact header lines below. Append optional columns only when supported. Quote fields with commas, double quotes or newlines correctly. Use plain decimal percentages with a % suffix, durations HH:MM or HH:MM:SS including totals over 24 hours, dates YYYY-MM-DD and preferably full ISO timestamps with UTC offsets for event times. Preserve source precision. Leave unavailable values blank and use Data notes only for short data-quality flags. Distinguish missing from measured zero.

CSV 1 — one row per tagged driver, including deactivated and zero-shift drivers. Append Samsara driver ID if available.
Driver name,Driver status,Total shifts worked,Total drive time (HH:MM),Avg drive time per shift (HH:MM),Avg on-duty time per shift (HH:MM),Avg garage departure time,Avg garage return time,Avg total break time per shift (HH:MM),Avg speeding percentage (pooled),Total speeding duration (HH:MM),Shifts with >=6:00 driving,% shifts meeting 6:30 target,Shifts with <6:00 driving,Shifts with <4:00 driving,Data notes

CSV 2 — authoritative individual shifts. Keep multiple same-day shifts separate. Append the columns Samsara driver ID, Shift ID and Speed-tracked driving duration (HH:MM) when available. Supply the actual speed-tracked duration for each shift wherever possible. Do not substitute total drive duration. The garage columns mean first drive segment start and last drive segment end, without street addresses.
Driver name,"Shift date (PT, date shift began)",On-duty start time,Garage departure time (first drive segment start),Garage return time (last drive segment end),Off-duty time,Total driving duration (HH:MM),Total on-duty duration (HH:MM),Total break duration (HH:MM),Total speeding duration (HH:MM),Speeding percentage,6h30m driving target achieved,First trip departed from (address),Last trip arrived at (address),Data notes

CSV 3 — one row per hub metric with the date window, eligible counts, exclusions and basis in the quoted Basis / note field.
Metric,Value,Basis / note

Report tagged and deactivated counts, drivers with activity, shift count, total and mean drive time, mean duty, break and first/last segment times, separate morning/afternoon times where possible, counts and percentages at >= 6h, >= 6h30, >= 7h, < 6h and < 4h, speeding seconds as duration, speed-tracked duration and pooled speeding percentage. Include the eligible denominator for each result. Calculate means from individual observations. Calculate pooled speed as 100 times total speeding seconds divided by total speed-tracked seconds over the same covered shifts. Leave it blank if unverified. Flag incomplete duty when start, finish or duty duration is absent and omit only that duty observation from mean duty. Keep drive and break observations. Separate totals from estimates and never label an estimate verified. Report discrepancies outside the CSV. Return parseable files with no prose or totals rows mixed into the first two.
```

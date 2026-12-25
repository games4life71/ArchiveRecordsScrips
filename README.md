c# Căutare în Arhivele Naționale (eANR)

Programe pentru căutarea dosarelor scanate pe descopera.arhivelenationale.ro,
descărcarea indexurilor de nume și extragerea paginilor din registre.

## Pornire pe Windows (fără instalări manuale)

1. Descarcă folderul (pe GitHub: **Code → Download ZIP**) și dezarhivează-l.
2. Dă dublu-click pe **`Porneste.bat`**.
   - Prima dată durează 1–3 minute: se descarcă singur tot ce trebuie (are nevoie de internet).
   - Dacă Windows afișează „Windows protected your PC”, apasă **More info → Run anyway**.
3. Programul se deschide în browser. **Nu închide fereastra neagră** cât timp îl folosești;
   când o închizi, programul se oprește.

Rezultatele (CSV-uri, indexuri, pagini extrase) se salvează în folderul `out`,
lângă program. Se pot schimba în tabul **Configurare**: toate folderele stau sub un
folder rădăcină „Data” (`CSV`, `IDX`, `Pages`, `PDF_Cache`, `Favorite`, `records_cache.json`,
`fonds_scans_cache.json`).
Când schimbi rădăcina, căile se actualizează singure; butonul **Încarcă structura**
creează folderele și salvează toate căile odată.

În tabul **Căutare**, la „Tot un fond”, coloana **Unitate (comuna)** arată titlurile unităților
de deasupra dosarului (de ex. comuna), iar filtrul după titlu caută și în ele. Numele lor se
citesc o dată pe fond și se țin în `fond_units_cache.json`. Bifa **Doar lista** sare peste
deschiderea fiecărui dosar: e mult mai
rapid, dar fără linkuri PDF și fără indexuri (păstrează doar fișierele dosarelor deja din cache).

În tabul **Favorite** alegi o pagină extrasă din `Pages`, îi dai un nume și o copiezi
în folderul `Favorite`, unde o poți deschide, descărca sau șterge.

În tabul **Fonduri** alegi județul dintr-o listă (cid-ul se completează singur; lista se ia
de pe site o singură dată și se ține în `counties.json`, butonul 🔄 o reîncarcă).
Lista de fonduri a unui județ se salvează în folderul `CSV` și se încarcă de acolo
data viitoare; butonul **Reîmprospătează lista de pe site** o descarcă din nou (paginile
listei se cer în paralel). Numărul de dosare scanate din fiecare fond se ține în
`fonds_scans_cache.json` și apare în tabel mereu când e în cache; la numărare se numără doar
fondurile care lipsesc din cache (sau toate, cu bifa „Renumără toate fondurile”). Butonul
**Numără dosarele scanate (fără reîmprospătare)** numără pe lista deja salvată, fără s-o
mai descarce.

## Pornire pe Mac / din terminal

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/streamlit run src/app.py
```

Scripturile pot fi rulate și direct, de exemplu `python3 src/script_arhive.py --help`.

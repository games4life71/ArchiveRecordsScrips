# Căutare în Arhivele Naționale (eANR)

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
lângă program. Se pot schimba în tabul **Configurare**.

## Pornire pe Mac / din terminal

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/streamlit run src/app.py
```

Scripturile pot fi rulate și direct, de exemplu `python3 src/script_arhive.py --help`.

# KRON -> EVRF (Weryfikacja i Transformacja)

**Wersja:** 1.1.0

**Wymagana wersja QGIS:** 3.34 lub nowszy.

**Autor:** Jakub Roman

## Opis

**KRON -> EVRF** to wtyczka do programu QGIS przeznaczona do weryfikacji zgodności oraz przeprowadzania transformacji wysokościowej rastrów Numerycznego Modelu Terenu (NMT) pomiędzy państwowymi układami wysokościowymi **PL-KRON86-NH** oraz **PL-EVRF2007-NH**.

Narzędzie automatyzuje proces kontroli jakości danych po przeliczeniu układów oraz umożliwia samodzielne wykonywanie transformacji w oparciu o siatkę różnic wysokościowych.

## Główne funkcjonalności

* **Weryfikacja par rastrów NMT:** Porównywanie rastrów źródłowych (PL-KRON86-NH) z wynikowymi (PL-EVRF2007-NH) w celu wykrycia rozbieżności i błędów transformacji.

* **Automatyczne parowanie arkuszy:** Inteligentne łączenie odpowiadających sobie plików NMT na podstawie:

  * zasięgu przestrzennego,

  * godła arkusza,

  * nazwy pliku.

* **Transformacja wysokościowa:** Przeliczanie rastrów NMT z układu PL-KRON86-NH do PL-EVRF2007-NH z wykorzystaniem rastra różnic.

* **Wybór metody próbkowania:** Obsługa interpolacji **biliniowej** oraz metody **najbliższego sąsiada** (Nearest Neighbor).

* **Ustandaryzowany zapis wyników:** Automatyczne generowanie plików wynikowych z zachowaniem spójnego nazewnictwa (`evrf_nmt_*.tif`).

* **Dane wejściowe:**

  * Rastry NMT w układzie PL-KRON86-NH (oraz opcjonalnie rastry w układzie PL-EVRF2007-NH do weryfikacji).

  * Raster różnic (siatka korekt wysokościowych) pomiędzy układami PL-KRON86-NH a PL-EVRF2007-NH (wymagany do modułu transformacji)

## Sposób użycia

### 1. Weryfikacja zgodności

1. Wskaż katalogi lub warstwy zawierające rastry NMT przed transformacją (`PL-KRON86-NH`) oraz po transformacji (`PL-EVRF2007-NH`).

2. Wybierz preferowaną metodę parowania plików (przestrzenna, po godle arkusza lub po nazwie).

3. Uruchom proces weryfikacji, aby wygenerować raport zgodności dla poszczególnych par arkuszy.

### 2. Transformacja wysokościowa

1. Wskaż pliki rastrów NMT w układzie `PL-KRON86-NH`.

2. Załaduj raster różnic wysokościowych.

3. Wybierz metodę próbkowania (*biliniowa* – zalecana dla danych ciągłych NMT, lub *najbliższy sąsiad*).

4. Wskaż folder docelowy. Przetworzone pliki zostaną zapisane zgodnie ze schematem `evrf_nmt_<nazwa_arkusza>.tif`.

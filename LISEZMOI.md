# Bot de signaux XAU/USD

Envoie une alerte Telegram **seulement** si ≥ 10 des 13 confluences sont alignées
(+ structure, multi-UT, pas d'annonce, R/R, bougie de déclenchement).
Chaque alerte = **3 positions** de même taille (lot total ÷ 3), même SL : pos. 1 → TP1, pos. 2 → TP2,
pos. 3 → TP3 (1R / 2R / 3R, TP1 ≥ 50 pips). À TP1 : « SL des positions 2 et 3 → point d'entrée ».
Sinon : silence.

## Mise en route (depuis l'iPhone, ~15 min)

1. **Twelve Data** (gratuit) : crée un compte sur twelvedata.com → copie ta clé API.
2. **Telegram** : ouvre @BotFather → `/newbot` → copie le token.
   Écris « salut » à ton nouveau bot, puis ouvre
   `https://api.telegram.org/bot<TOKEN>/getUpdates` et copie `"chat":{"id": ...}` (ton chat id).
3. **GitHub** : crée un dépôt, puis « Add file → Create new file » pour ces 3 fichiers
   (tape le chemin complet dans le nom, colle le contenu) :
   `bot.py` · `requirements.txt` · `.github/workflows/signals.yml`
4. **Secrets** : Settings → Secrets and variables → Actions → New repository secret, ×3 :
   `TWELVEDATA_API_KEY` · `TELEGRAM_BOT_TOKEN` · `TELEGRAM_CHAT_ID`
5. **Test** : onglet Actions → gold-signals → Run workflow → mode `test-telegram`.
   Tu dois recevoir « Bot XAU/USD connecté ».
6. **Backtest** : même chose avec le mode `backtest` (résultat dans les logs du run).
   Lis-le AVANT de te fier aux signaux.

Ensuite il tourne seul toutes les 15 min en semaine, téléphone éteint ou pas.

## Réglages (en haut de bot.py)

| Quoi | Où |
|---|---|
| Nombre mini de confluences (13 = tout aligné) | `MIN_CONFLUENCES` (10 par défaut) |
| TP1 minimum | `MIN_TP1_PIPS` (50 pips = 5 $, 1 pip = 0,10 $) |
| Distance des TP (en R) | `TP1_R`, `TP2_R`, `TP3_R` (1 / 2 / 3) |
| Langue des alertes | variable `BOT_LANG` = `fr` ou `en` |
| Annonces bloquantes | `NEWS_BEFORE_MIN`, `NEWS_AFTER_MIN` |

## À savoir

- Les règles sont très sélectives : peu de signaux, c'est normal.
- Données : Twelve Data (gratuit : 800 requêtes/jour, le bot en utilise ~260). Si `XAU/USD`
  n'est pas inclus dans ton offre gratuite, le run échoue et tu reçois une alerte ⚠️.
- Calendrier économique : flux gratuit Forex Factory. S'il est injoignable, le bot ne signale
  rien par prudence.
- Les prix viennent de Twelve Data, pas de Vantage : l'écart de quelques cents est possible.
- Le bot n'exécute aucun ordre. Ce n'est pas un conseil financier.

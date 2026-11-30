ЗАПУСК (безкоштовно, через GitHub Actions)

1. Створіть токен: https://lichess.org/account/oauth/token/create?scopes[]=tournament:write&description=Turnir+bot
2. Створіть приватний репозиторій на github.com.
3. Завантажте turnir.py у корінь репозиторію.
4. Add file > Create new file, назва .github/workflows/turnir.yml, вставте вміст turnir.yml.
5. Settings > Secrets and variables > Actions > New repository secret:
   назва LICHESS_TOKEN, значення - ваш токен.
6. Перевірка: Actions > Lichess arenas > Run workflow (у середу до 20:00 або в суботу до 18:00).
   Увага: запуск створює справжні турніри. Повторний запуск створить дублікати.

Час, назви та команду змінюйте у блоці НАЛАШТУВАННЯ у turnir.py.
Перевірка на комп'ютері без створення: python turnir.py --test

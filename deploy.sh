#!/bin/bash
# Публикация site/ на GitHub Pages (ветка gh-pages). Нужен вход: gh auth login
set -e
cd "$(dirname "$0")"
REPO=perez-model
OWNER=$(gh api user -q .login)
gh auth setup-git
if ! gh repo view "$OWNER/$REPO" >/dev/null 2>&1; then
  gh repo create "$REPO" --public --description "Perez, universal model. Landing page"
fi
git remote remove origin 2>/dev/null || true
git remote add origin "https://github.com/$OWNER/$REPO.git"
# Перез сам меняет фото через Telegram-бота (bot/perez_bot.py): он коммитит в main.
# Если в origin/main есть его коммиты, которых нет тут, не выкладываем, иначе затрём его фото.
git fetch -q origin main 2>/dev/null || true
if git rev-parse -q --verify origin/main >/dev/null && ! git merge-base --is-ancestor origin/main main; then
  echo "СТОП: на GitHub есть новые правки (бот Переза). Сначала: git pull --rebase origin main, потом python3 build.py и снова ./deploy.sh"
  exit 1
fi
git push -u origin main
git push origin "$(git subtree split --prefix site main)":refs/heads/gh-pages --force
gh api -X POST "repos/$OWNER/$REPO/pages" -f "source[branch]=gh-pages" -f "source[path]=/" >/dev/null 2>&1 || true
echo "https://$OWNER.github.io/$REPO/"

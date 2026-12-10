"""Plain-text files: users, prompt and KEY=VALUE env updates (from `main.py`).

No configuration state is touched here: these read and write the shipped text
files. Re-exported by `main`, so callers are unchanged.
"""

from __future__ import annotations

import os
import re


def load_users_from_file(filename):
    """
    Загружает список пользователей из файла
    Args:
        filename: Путь к файлу со списком пользователей
    Returns:
        Список имен пользователей
    """
    if not os.path.exists(filename):
        print(f"⚠️ Файл {filename} не найден, используется пустой список")
        return []
    
    try:
        with open(filename, 'r', encoding='utf-8') as f:
            content = f.read()
        
        # Удаляем комментарии (строки начинающиеся с #)
        lines = [line.strip() for line in content.split('\n')
                 if line.strip() and not line.strip().startswith('#')]
        
        # Обрабатываем каждую строку
        users = []
        for line in lines:
            # ИСПРАВЛЕНИЕ: Разделяем только по запятой и точке с запятой
            # НЕ разделяем по пробелам, чтобы сохранить составные имена
            if ',' in line or ';' in line:
                parts = re.split(r'[,;]+', line)
                users.extend([p.strip() for p in parts if p.strip()])
            else:
                # Если нет разделителей - вся строка это одно имя
                users.append(line.strip())
        
        return users
        
    except Exception as e:
        print(f"❌ Ошибка при чтении {filename}: {e}")
        return []


def load_prompt_from_file(filename):
    """
    Загружает промпт из файла
    
    Args:
        filename: Путь к файлу с промптом
    
    Returns:
        Текст промпта или дефолтный промпт при ошибке
    """
    if not os.path.exists(filename):
        print(f"⚠️  Файл {filename} не найден, используется дефолтный промпт")
        return "Проанализируй сообщения и создай структурированную выжимку."
    
    try:
        with open(filename, 'r', encoding='utf-8') as f:
            return f.read().strip()
    except Exception as e:
        print(f"❌ Ошибка при чтении {filename}: {e}")
        return "Проанализируй сообщения и создай структурированную выжимку."


def save_users_to_file(filename, users):
    """
    Сохраняет список пользователей в файл
    
    Args:
        filename: Путь к файлу
        users: Список пользователей
    """
    try:
        with open(filename, 'w', encoding='utf-8') as f:
            f.write("# Автоматически обновлено ботом\n")
            f.write("# Можно редактировать вручную\n\n")
            for user in users:
                f.write(f"{user}\n")
        return True
    except Exception as e:
        print(f"❌ Ошибка при сохранении {filename}: {e}")
        return False


def save_prompt_to_file(filename, prompt):
    """
    Сохраняет промпт в файл
    
    Args:
        filename: Путь к файлу
        prompt: Текст промпта
    """
    try:
        with open(filename, 'w', encoding='utf-8') as f:
            f.write(prompt)
        return True
    except Exception as e:
        print(f"❌ Ошибка при сохранении {filename}: {e}")
        return False


def update_env_value(filename, key, value):
    """
    Обновляет или добавляет переменную окружения в файле KEY=VALUE
    
    Args:
        filename: Путь к файлу
        key: Имя переменной
        value: Значение переменной
    """
    if not os.path.exists(filename):
        print(f"⚠️  Файл {filename} не найден")
        return False
    
    try:
        with open(filename, 'r', encoding='utf-8') as f:
            lines = f.read().splitlines()
        
        updated = False
        new_lines = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith('#') or '=' not in stripped:
                new_lines.append(line)
                continue
            
            current_key = stripped.split('=', 1)[0].strip()
            if current_key == key:
                new_lines.append(f"{key}={value}")
                updated = True
            else:
                new_lines.append(line)
        
        if not updated:
            if new_lines and new_lines[-1] != '':
                new_lines.append('')
            new_lines.append(f"{key}={value}")
        
        with open(filename, 'w', encoding='utf-8') as f:
            f.write('\n'.join(new_lines) + '\n')
        
        return True
    except Exception as e:
        print(f"❌ Ошибка при обновлении {filename}: {e}")
        return False

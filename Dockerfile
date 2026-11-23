FROM python:3.10-slim

# Տեղադրում ենք Node.js և npm, քանի որ app.js ունես
RUN apt-get update && apt-get install -y \
    curl \
    && curl -sL https://deb.nodesource.com/setup_18.x | bash - \
    && apt-get install -y nodejs \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Նախ տեղադրում ենք Python կախվածությունները
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Եթե ունես package.json Node-ի համար
COPY package*.json ./
RUN if [ -f package.json ]; then npm install; fi

# Քաշում ենք մնացած բոլոր ֆայլերը
COPY . .

# Որպեսզի աշխատի կոնտեյները (կարող ես փոխել՝ կախված նրանից ինչն է գլխավորը՝ app.js թե bot.py)
CMD ["python", "bot.py"]
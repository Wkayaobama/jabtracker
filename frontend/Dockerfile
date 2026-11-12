FROM node:22-alpine

WORKDIR /app

# package-lock.json is required. `npm ci` installs exactly what it lists and
# fails if it disagrees with package.json, so the image cannot pick up a
# dependency version nobody tested.
COPY package.json package-lock.json ./
RUN npm ci && cp package-lock.json node_modules/.package-lock.stamp

COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

COPY . .

EXPOSE 5173

HEALTHCHECK --interval=10s --timeout=5s --start-period=60s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1:5173/ || exit 1

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["npm", "run", "dev"]

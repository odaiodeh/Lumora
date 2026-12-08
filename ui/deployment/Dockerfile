ARG NODE_BASE=node:22-alpine
ARG NGINX_BASE=nginx:1.27-alpine

FROM ${NODE_BASE} AS build
ENV NODE_ENV=production
WORKDIR /ui

RUN corepack enable && corepack prepare pnpm@10.13.1 --activate

COPY ui/package.json ui/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile --prod=false

COPY ui/ ./
RUN pnpm build

FROM ${NGINX_BASE} AS serve
RUN apk add --no-cache gettext \
    && mkdir -p /var/cache/nginx /var/log/nginx /etc/nginx/ssl /opt/app-root/src \
    && chown -R 101:0 /var/cache/nginx /var/log/nginx /etc/nginx /opt/app-root/src /usr/share/nginx/html \
    && chmod -R g+rwx /var/cache/nginx /var/log/nginx /etc/nginx /opt/app-root/src /usr/share/nginx/html

COPY ui/deployment/entrypoint.sh /opt/app-root/src/entrypoint.sh
RUN chmod +x /opt/app-root/src/entrypoint.sh

COPY --from=build /ui/build /usr/share/nginx/html
COPY ui/deployment/nginx.conf.template /etc/nginx/nginx.conf.template

# Never bake TLS certificates or private secrets into container images;
# mount TLS certificates at runtime when enabling HTTPS.
USER 101
EXPOSE 8080
ENTRYPOINT ["/opt/app-root/src/entrypoint.sh"]

const http = require('node:http');
const { getDefaultConfig } = require('expo/metro-config');

module.exports = (appRoot) => {
  const config = getDefaultConfig(appRoot);
  config.server.enhanceMiddleware = (metro) => (req, res, next) => {
    if (!req.url.startsWith('/api/')) return metro(req, res, next);
    const proxied = http.request({ host: '127.0.0.1', port: process.env.API_PORT || 8000, path: req.url, method: req.method, headers: req.headers }, (answer) => {
      res.writeHead(answer.statusCode, answer.headers);
      answer.pipe(res);
    });
    proxied.on('error', () => res.writeHead(502).end());
    req.pipe(proxied);
  };
  return config;
};

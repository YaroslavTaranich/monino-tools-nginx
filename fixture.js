// Only on new, isolated verification volumes. Migration 002 expects admin 43.
const { Sequelize } = require('sequelize');
const { initialSchema } = require('./dist/database/migrations/001-initial-schema');
const env = process.env;
const sequelize = new Sequelize(env.POSTGRES_DB, env.POSTGRES_USER, env.POSTGRES_PASSWORD,
  { dialect: 'postgres', host: 'postgres', logging: false });
(async () => {
  const [[{ empty }]] = await sequelize.query(
    "SELECT NOT EXISTS (SELECT FROM pg_tables WHERE schemaname='public') AS empty");
  if (!empty || env.POSTGRES_DB !== 'i2') throw Error('Expected empty test database');
  await sequelize.transaction(async transaction => {
    await initialSchema.up({sequelize, transaction});
    await sequelize.query(`INSERT INTO "user"(id,name,role,password)
      VALUES(43,'fixture','admin',:password)`, {
      transaction, replacements: { password: await require('bcrypt').hash('local-fixture', 8) }
    });
    await sequelize.query(`INSERT INTO categories(name,label,title,description,html_title,html_description,image)
      VALUES ('drills','Drills','Drills','Drills','Drills','Drills','image/test.png');
      INSERT INTO tools(name,label,title,description,specification,html_title,html_description,image,price,zalog,tool_type,"categoryId")
      VALUES ('drill','Drill','Drill','test','[]','Drill','Drill','image/test.png',1,1,'Drill',1),
      ('drill2','Drill2','Drill2','test','[]','Drill2','Drill2','image/test.png',1,1,'Drill',1)`, {transaction});
  });
  const fs = require('fs');
  fs.mkdirSync('/app/static/image', {recursive:true});
  fs.writeFileSync('/app/static/image/test.png', await require('sharp')({
    create:{width:8,height:8,channels:3,background:'red'}}).png().toBuffer());
  fs.copyFileSync('/app/static/image/test.png','/app/static/image/gallery.png');
})().finally(() => sequelize.close());

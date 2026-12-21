const request = async (url, status=200, options={}) => {
  const res = await fetch(url, {...options, redirect:'manual', signal:AbortSignal.timeout(10000)});
  if (res.status !== status) throw Error('Unexpected HTTP status ' + res.status + ' ' + url);
  return res;
};
(async () => {
  const api = 'http://api:3000';
  const site = 'http://user:3000';
  await request(api + '/health');
  await request(api + '/auth/profile',401);
  await request(api + '/auth/reg',404,{method:'POST'});
  await request(api + '/user',404);
  await request('http://admin/healthz');
  await request('http://admin/');
  await request(site + '/');
  const categories = await (await request(api + '/category')).json();
  const tools = await (await request(api + '/tools')).json();
  const types = await (await request(api + '/tool-types')).json();
  const item = tools.find(t => t.images?.length && categories.some(c => c.id === t.categoryId));
  if (!item || !types.length || tools.some(t => 'image' in t || !Array.isArray(t.images)
      || !t.toolType || t.toolType.id !== t.tool_type_id || t.images.length > 5
      || (t.images.length && t.images.filter(i=>i.is_cover).length !== 1))) throw Error('Catalog contract');
  const category = categories.find(c => c.id === item.categoryId);
  const card = await (await request(api + '/tools/' + item.id)).json();
  if (!card.images.length) throw Error('Missing gallery');
  await request(api + '/file/' + card.images[0].storage_key);
  const url = site + '/' + encodeURIComponent(category.name);
  const single = tools.filter(t => t.categoryId === item.categoryId).length === 1;
  const page = await request(url,single ? 307 : 200);
  if (single && page.headers.get('location') !== '/' + category.name + '/' + item.name + '/') {
    throw Error('Wrong category redirect');
  }
  const html = await (await request(url + '/' + encodeURIComponent(item.name))).text();
  if (!html.includes(card.images[0].storage_key)) throw Error('Gallery not rendered');
  if (process.env.PROBE_FIXTURE) {
    const login = await request(api+'/auth/login',200,{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({name:'fixture',password:'local-fixture'})});
    const headers = {Cookie:login.headers.get('set-cookie').split(';')[0]};
    await request(api+'/auth/profile',200,{headers});
    await request(api+'/auth/logout',204,{method:'POST',headers});
  }
})().catch(error => {console.error(error.message); process.exit(1)});

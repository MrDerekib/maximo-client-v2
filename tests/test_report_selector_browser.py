"""Real DOM and native report-row events; strictly offline Edge fixture."""
import tests
import os
from pathlib import Path
from unittest import TestCase,skipUnless
from selenium import webdriver
from selenium.webdriver.edge.options import Options

ROOT=Path(__file__).resolve().parents[1]
FIXTURE=(ROOT/'tests'/'fixtures'/'report_selector.html').as_uri()
SCRIPT=(ROOT/'browser_extension'/'report_selector.js').read_text(encoding='utf-8')


@skipUnless(os.environ.get('MAXIMO_BROWSER_TESTS')=='1','Set MAXIMO_BROWSER_TESTS=1 for offline Edge tests')
class ReportSelectorBrowserTests(TestCase):
    @classmethod
    def setUpClass(cls):
        options=Options();options.add_argument('--headless=new')
        cls.driver=webdriver.Edge(options=options);cls.driver.set_script_timeout(10)

    @classmethod
    def tearDownClass(cls):
        cls.driver.quit()

    def setUp(self):
        self.driver.get(FIXTURE);self.driver.execute_script(SCRIPT)

    def select(self,kind='warehouse',initial=0,ot='9000100'):
        self.assertEqual(self.driver.current_url,FIXTURE)
        self.driver.execute_script('reset(arguments[0],arguments[1])',kind,initial)
        return self.driver.execute_async_script('''
          const ot=arguments[0],done=arguments[arguments.length-1];
          MaximoReportSelector.selectRepairReport(
            step=>Promise.resolve(MaximoReportSelector.reportSelectorStep({...step,ot})),async()=>{},
            {timeoutMs:1000,pollMs:10,maxPages:10})
            .then(done).catch(error=>done({error:error.message}));
        ''',ot)

    def test_technician_first_page_and_warehouse_second_page_select_the_same_report_once(self):
        for kind,pages in (('technician',1),('warehouse',2)):
            result=self.select(kind)
            self.assertEqual(result,{'clicked':True,'pagesChecked':pages})
            self.assertEqual(self.driver.execute_script('return [reportClicks,selected]'),[1,'Parte de reparación'])

    def test_second_boixeres_variant_can_reopen_the_dialog_on_its_last_page(self):
        result=self.select('warehouse',1)
        self.assertEqual(result,{'clicked':True,'pagesChecked':2})
        self.assertEqual(self.driver.execute_script('return [reportClicks,turns]'),[1,2])

    def test_missing_duplicate_or_different_ot_never_selects_any_report(self):
        for kind,ot in (('missing','9000100'),('duplicate','9000100'),('warehouse','9000101')):
            result=self.select(kind,ot=ot)
            self.assertIn('error',result)
            self.assertEqual(self.driver.execute_script('return reportClicks'),0)

    def test_request_already_open_blocks_a_second_report_selection(self):
        self.assertTrue(self.select()['clicked'])
        state=self.driver.execute_script('return MaximoReportSelector.reportSelectorStep({ot:"9000100",operation:"read"})')
        self.assertEqual(state,{'ok':False,'reason':'modal'})
        self.assertEqual(self.driver.execute_script('return reportClicks'),1)

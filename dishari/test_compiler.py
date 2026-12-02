import unittest
from normalizer import normalize
from verifier import verify

class Tests(unittest.TestCase):
    def test_numbers(self):
        for raw,value in [('₹50,000','50000'),('Rs 2.5 lakh','250000.0'),('₹2 crore','20000000'),('INR 1,25,00,000','12500000'),('4.5 per cent','4.5'),('0.5 ha','0.5')]:
            with self.subTest(raw=raw): self.assertEqual(normalize(raw)[0].value,value)
    def test_invalid(self):
        for raw in ['₹1,2,3','-2 acres','150%']:
            self.assertIsNotNone(normalize(raw)[0].error)
    def test_rules(self):
        r=verify('Annual income must not exceed ₹2,50,000. Loan amount at least INR 50,000.')
        self.assertEqual(r['status'],'candidate_verified')
        self.assertEqual([x['operator'] for x in r['candidates']],['lte','gte'])
        self.assertFalse(r['publication_authorized'])
    def test_review(self):
        for raw in ['Previously loan amount is ₹50,000.','Loan amount at least ₹50,000. Loan amount below ₹50,000.','Landholding is 5 bighas.','Loan amount is 5 lakh.','Loan amount is ₹50,000 or ₹60,000.','Section 3.2']:
            self.assertEqual(verify(raw)['status'],'manual_review',raw)
    def test_offsets(self):
        text='Interest rate is 4.5%.'
        e=normalize(text)[0]
        self.assertEqual(text[e.start:e.end],e.raw)

if __name__=='__main__': unittest.main()

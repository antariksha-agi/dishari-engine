import json
import http
import os
import string
import re
def normalizer(text): 
  monetaryResult = re.findall(r"(\$|₹|Rs|INR)\s*([\d,.]+)(?:\s+(lakh|Lakh|cr|Cr))?|([\d,.]+)\s+(lakh|Lakh|cr|Cr)",text,re.IGNORECASE)
  secondaryResult= re.findall(r"([\d,.]+)\s*(%|percent|per\s+cent)",text,re.IGNORECASE)
  measurementResult = re.findall(r"([\d,.]+)\s*(hectares?|bigha?|acres?|sq\s+m|sq\s+ft|ha)\b",text,re.IGNORECASE)
  for i in range(0,len(monetaryResult)):
       print(monetaryResult[i])
  print("\n")
  for i in range(0,len(secondaryResult)):
      print(secondaryResult[i])
  print("\n")
  for i in range(0,len(measurementResult)):
      print(measurementResult[i])
  print("\n")
  return 

print(normalizer("Farmers can avail loans up to Rs 2.5 lakh."))
print(normalizer("The annual interest rate is 4.5%."))
print(normalizer("The applicant must own at least 2 hectares."))
print(normalizer("Farmers owning less than 2 hectares are eligible for loans up to ₹3 lakh at an interest rate of 7%."))
print(normalizer("The minimum loan amount is ₹5 lakh while the maximum is ₹2 lakh."))
print(normalizer("xyz ₹500 abc 25% random 2 acres."))
print(normalizer("The scheme was introduced in 2024."))
print(normalizer("The government allocated INR 1,25,00,000."))
print(normalizer("The previous loan limit was ₹2 lakh, which has now been increased to ₹5 lakh."))
print(normalizer(""))
